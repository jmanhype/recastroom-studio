# SPDX-License-Identifier: MIT
"""Canonical, validated, private recipe-package transfer."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json

from .native_effect import NATIVE_EFFECT_MANIFEST
from .native_effect_contract import NativeEffectContract, NativeEffectContractError
from .recipe_manifest import RecipeManifest, RecipePackage, RecipePackageProvenance
from .recipe_manifest_service import RecipeManifestConflictError, RecipeManifestService
from .workspace_store import AssetRecord, WorkspaceStore, WorkspaceStoreError


class RecipePackageServiceError(WorkspaceStoreError):
    """A package cannot be safely transferred."""


class RecipePackageConflictError(RecipePackageServiceError):
    """An immutable package identity was presented with different bytes."""


@dataclass(frozen=True)
class RecipePackageReceipt:
    package: RecipePackage
    canonical_json: str
    exact_byte_sha256: str
    manifest_content_sha256: str

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "package": self.package.as_dict(),
            "canonical_json": self.canonical_json,
            "hashes": {
                "exact_package_bytes_sha256": self.exact_byte_sha256,
                "manifest_content_sha256": self.manifest_content_sha256,
            },
        }


def package_id_for(manifest: RecipeManifest) -> str:
    identity = hashlib.sha256(f"{manifest.recipe_id}\0{manifest.version}".encode("utf-8")).hexdigest()
    return f"recipe-package-{identity[:32]}"


def _package_filename(package: RecipePackage) -> str:
    identity = hashlib.sha256(f"{package.package_id}\0{package.version}".encode("utf-8")).hexdigest()
    return f"recipe-package-{identity}.json"


def _manifest_filename(recipe_id: str, version: str) -> str:
    identity = hashlib.sha256(f"{recipe_id}\0{version}".encode("utf-8")).hexdigest()
    return f"recipe-{identity}.json"


def _native_contract_filename(contract: NativeEffectContract) -> str:
    identity = hashlib.sha256(f"{contract.recipe_id}\0{contract.recipe_version}\0"
                              f"{contract.manifest_sha256}".encode("utf-8")).hexdigest()
    return f"native-effect-contract-{identity}.json"


def _native_contract(manifest: RecipeManifest) -> NativeEffectContract | None:
    pinned = NATIVE_EFFECT_MANIFEST
    effect_shaped = (manifest.category == pinned.category
                     and manifest.input_contract == pinned.input_contract
                     and (manifest.recipe_id == pinned.recipe_id or manifest.action == pinned.action
                          or "Whole frame" in manifest.badges))
    if not effect_shaped:
        return None
    try:
        return NativeEffectContract.from_recipe(manifest)
    except NativeEffectContractError as error:
        raise RecipePackageServiceError(
            "native effect package does not match the pinned whole_frame_look contract"
        ) from error


def receipt_for(package: RecipePackage) -> RecipePackageReceipt:
    canonical = package.to_json()
    return RecipePackageReceipt(
        package,
        canonical,
        hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        package.manifest.canonical_sha256,
    )


class RecipePackageService:
    """Export project-owned manifests and import fully validated package bytes."""

    def __init__(self, store: WorkspaceStore) -> None:
        if not isinstance(store, WorkspaceStore):
            raise RecipePackageServiceError("package service requires the active WorkspaceStore")
        self._store = store
        self._manifests = RecipeManifestService(store)

    def export_package(
        self,
        project_id: str,
        recipe_id: str,
        version: str,
        *,
        owner_approved: bool,
        source: str,
        license: str,
        wording: str,
    ) -> RecipePackage:
        if owner_approved is not True:
            raise RecipePackageServiceError("owner approval must be explicitly true before export")
        try:
            provenance = RecipePackageProvenance(
                owner_approved=True,
                source=source,
                license=license,
                wording=wording,
            )
        except ValueError as error:
            raise RecipePackageServiceError(f"invalid package provenance: {error}") from error
        matches = [
            item for item in self._manifests.list(project_id)
            if item.recipe_id == recipe_id and item.version == version
        ]
        if not matches:
            raise RecipePackageServiceError("project recipe not found")
        manifest = matches[0]
        return RecipePackage(
            schema_version=1,
            package_id=package_id_for(manifest),
            version="v1",
            shareability="private",
            provenance=provenance,
            manifest=manifest,
        )

    def export_package_by_id(
        self,
        project_id: str,
        package_id: str,
        *,
        owner_approved: bool,
        source: str,
        license: str,
        wording: str,
    ) -> RecipePackage:
        for manifest in self._manifests.list(project_id):
            if package_id_for(manifest) == package_id:
                return self.export_package(
                    project_id,
                    manifest.recipe_id,
                    manifest.version,
                    owner_approved=owner_approved,
                    source=source,
                    license=license,
                    wording=wording,
                )
        raise RecipePackageServiceError("project recipe package not found")

    def import_package(self, project_id: str, payload: RecipePackage) -> AssetRecord:
        if not isinstance(payload, RecipePackage):
            raise RecipePackageServiceError("package must be a typed RecipePackage")
        if payload.package_id != package_id_for(payload.manifest):
            raise RecipePackageServiceError("package ID does not match its manifest identity")
        if payload.provenance.owner_approved is not True:
            raise RecipePackageServiceError("package owner approval must be true")

        native_contract = _native_contract(payload.manifest)
        native_canonical = native_contract.to_json().encode("utf-8") if native_contract else b""
        native_filename = _native_contract_filename(native_contract) if native_contract else ""
        native_existing = (
            next((item for item in self._store.list_native_effect_contract_assets(project_id)
                  if item.filename == native_filename), None)
            if native_contract is not None else None
        )
        if native_existing is not None:
            if self._store.resolve_asset(native_existing.asset_id).path.read_bytes() != native_canonical:
                raise RecipePackageConflictError(
                    "native effect contract identity already exists with different canonical bytes"
                )

        canonical = payload.to_json().encode("utf-8")
        filename = _package_filename(payload)
        package_existing = next(
            (item for item in self._store.list_recipe_package_assets(project_id)
             if item.filename == filename),
            None,
        )
        if package_existing is not None:
            if self._store.resolve_asset(package_existing.asset_id).path.read_bytes() != canonical:
                raise RecipePackageConflictError(
                    "package ID and version already exist with different canonical bytes"
                )

        manifest_filename = _manifest_filename(payload.manifest.recipe_id, payload.manifest.version)
        manifest_existing = next(
            (item for item in self._store.list_recipe_manifest_assets(project_id)
             if item.filename == manifest_filename),
            None,
        )
        if manifest_existing is not None:
            existing_bytes = self._store.resolve_asset(manifest_existing.asset_id).path.read_bytes()
            if existing_bytes != payload.manifest.to_json().encode("utf-8"):
                raise RecipeManifestConflictError(
                    "recipe ID and version already exist with different canonical bytes"
                )

        self._manifests.save(project_id, payload.manifest)
        if native_contract is not None and native_existing is None:
            self._store.stage_asset(project_id, native_filename, io.BytesIO(native_canonical),
                                    role="native_effect_contract", protected=True)
        if package_existing is not None:
            return package_existing
        return self._store.stage_asset(project_id, filename, io.BytesIO(canonical),
                                       role="recipe_package", protected=True)

    def list(self, project_id: str) -> tuple[RecipePackage, ...]:
        result: list[RecipePackage] = []
        for record in self._store.list_recipe_package_assets(project_id):
            resolved = self._store.resolve_asset(record.asset_id)
            try:
                payload = json.loads(resolved.path.read_text(encoding="utf-8"))
                package = RecipePackage.from_json(payload)
            except (OSError, UnicodeError, ValueError) as error:
                raise RecipePackageServiceError("stored recipe package is malformed") from error
            if resolved.path.read_text(encoding="utf-8") != package.to_json():
                raise RecipePackageServiceError("stored package bytes are not canonical")
            if package.package_id != package_id_for(package.manifest):
                raise RecipePackageServiceError("stored package identity is invalid")
            result.append(package)
        return tuple(result)

    def list_native_effect_contracts(self, project_id: str) -> tuple[NativeEffectContract, ...]:
        result: list[NativeEffectContract] = []
        for record in self._store.list_native_effect_contract_assets(project_id):
            resolved = self._store.resolve_asset(record.asset_id)
            try:
                text = resolved.path.read_text(encoding="utf-8")
                contract = NativeEffectContract.model_validate_json(text)
            except (OSError, UnicodeError, ValueError) as error:
                raise RecipePackageServiceError("stored native effect contract is malformed") from error
            if text != contract.to_json():
                raise RecipePackageServiceError("stored native effect contract bytes are not canonical")
            result.append(contract)
        return tuple(result)
