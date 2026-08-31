from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

from .metrics import ARTIFACT_CLEANUP, IMAGE_ASSET_CLEANUP
from .repositories import AuditContext

logger = logging.getLogger(__name__)

_RELEASE_LOCK_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class ArtifactCleanupService:
    """Delete expired objects safely while retaining lifecycle metadata."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.settings = runtime.settings
        self.lock_key = f"{self.settings.queue_stream}:artifact-cleanup-lock"

    async def run_once(self) -> int:
        """Delete one bounded batch per enabled retention class."""
        deleted = 0
        if self.settings.artifact_retention_days is not None:
            deleted += await self._cleanup_artifacts()
        if getattr(self.settings, "image_asset_cleanup_enabled", False):
            deleted += await self._cleanup_image_assets()
        return deleted

    async def _cleanup_artifacts(self) -> int:
        claim_token = uuid4().hex
        artifacts = await self.runtime.jobs.claim_expired_artifacts(
            claim_token=claim_token,
            limit=self.settings.artifact_cleanup_batch_size,
            lease_seconds=self.settings.artifact_cleanup_lease_seconds,
        )
        if not artifacts:
            ARTIFACT_CLEANUP.labels("empty").inc()
            return 0

        deleted = 0
        for artifact in artifacts:
            try:
                renewed = await self.runtime.jobs.renew_artifact_cleanup_claim(
                    artifact.id,
                    artifact.tenant_id,
                    claim_token=claim_token,
                )
            except Exception:  # noqa: BLE001
                ARTIFACT_CLEANUP.labels("claim_renewal_failed").inc()
                logger.exception(
                    "artifact cleanup claim renewal failed",
                    extra={"artifact_id": artifact.id},
                )
                continue
            if not renewed:
                ARTIFACT_CLEANUP.labels("claim_lost").inc()
                continue

            try:
                await asyncio.to_thread(
                    self.runtime.object_store.delete,
                    artifact.object_key,
                )
            except Exception:  # noqa: BLE001
                ARTIFACT_CLEANUP.labels("object_delete_failed").inc()
                logger.exception(
                    "expired artifact object deletion failed",
                    extra={"artifact_id": artifact.id},
                )
                await self._release_artifact_claim(artifact, claim_token)
                continue

            try:
                marked = await self.runtime.jobs.mark_artifact_deleted(
                    artifact.id,
                    artifact.tenant_id,
                    claim_token=claim_token,
                    audit=AuditContext(
                        request_id=f"retention-{uuid4().hex}",
                        action="artifact.expired",
                        resource_type="artifact",
                        outcome="deleted",
                        metadata={"retention_cleanup": True},
                    ),
                )
            except Exception:  # noqa: BLE001
                ARTIFACT_CLEANUP.labels("metadata_update_failed").inc()
                logger.exception(
                    "expired artifact metadata update failed",
                    extra={"artifact_id": artifact.id},
                )
                await self._release_artifact_claim(artifact, claim_token)
                continue
            if not marked:
                ARTIFACT_CLEANUP.labels("claim_lost").inc()
                continue

            deleted += 1
            ARTIFACT_CLEANUP.labels("deleted").inc()
        return deleted

    async def _cleanup_image_assets(self) -> int:
        claim_token = uuid4().hex
        assets = await self.runtime.image_assets.claim_expired_unreferenced(
            claim_token=claim_token,
            limit=self.settings.artifact_cleanup_batch_size,
            lease_seconds=self.settings.artifact_cleanup_lease_seconds,
        )
        if not assets:
            IMAGE_ASSET_CLEANUP.labels("empty").inc()
            return 0

        deleted = 0
        for asset in assets:
            try:
                renewed = await self.runtime.image_assets.renew_cleanup_claim(
                    asset.id,
                    asset.tenant_id,
                    claim_token=claim_token,
                )
            except Exception:  # noqa: BLE001
                IMAGE_ASSET_CLEANUP.labels("claim_renewal_failed").inc()
                logger.exception(
                    "image asset cleanup claim renewal failed",
                    extra={"image_asset_id": asset.id},
                )
                continue
            if not renewed:
                IMAGE_ASSET_CLEANUP.labels("claim_lost").inc()
                continue

            try:
                await asyncio.to_thread(
                    self.runtime.object_store.delete,
                    asset.object_key,
                )
            except Exception:  # noqa: BLE001
                IMAGE_ASSET_CLEANUP.labels("object_delete_failed").inc()
                logger.exception(
                    "expired image asset object deletion failed",
                    extra={"image_asset_id": asset.id},
                )
                await self._release_image_claim(asset, claim_token)
                continue

            try:
                marked = await self.runtime.image_assets.mark_deleted(
                    asset.id,
                    asset.tenant_id,
                    claim_token=claim_token,
                    audit=AuditContext(
                        request_id=f"retention-{uuid4().hex}",
                        action="image_asset.expired",
                        resource_type="image_asset",
                        outcome="deleted",
                        metadata={"retention_cleanup": True},
                    ),
                )
            except Exception:  # noqa: BLE001
                IMAGE_ASSET_CLEANUP.labels("metadata_update_failed").inc()
                logger.exception(
                    "expired image asset metadata update failed",
                    extra={"image_asset_id": asset.id},
                )
                await self._release_image_claim(asset, claim_token)
                continue
            if not marked:
                IMAGE_ASSET_CLEANUP.labels("claim_lost").inc()
                continue

            deleted += 1
            IMAGE_ASSET_CLEANUP.labels("deleted").inc()
        return deleted

    async def _release_artifact_claim(self, artifact, claim_token: str) -> None:
        try:
            await self.runtime.jobs.release_artifact_cleanup_claim(
                artifact.id,
                artifact.tenant_id,
                claim_token=claim_token,
            )
        except Exception:  # noqa: BLE001
            ARTIFACT_CLEANUP.labels("claim_release_failed").inc()
            logger.exception(
                "artifact cleanup claim release failed",
                extra={"artifact_id": artifact.id},
            )

    async def _release_image_claim(self, asset, claim_token: str) -> None:
        try:
            await self.runtime.image_assets.release_cleanup_claim(
                asset.id,
                asset.tenant_id,
                claim_token=claim_token,
            )
        except Exception:  # noqa: BLE001
            IMAGE_ASSET_CLEANUP.labels("claim_release_failed").inc()
            logger.exception(
                "image asset cleanup claim release failed",
                extra={"image_asset_id": asset.id},
            )

    async def run_once_with_lease(self) -> int:
        """Run cleanup under a Redis lease so every Worker can share the loop."""
        token = uuid4().hex
        try:
            acquired = await self.runtime.queue.redis.set(
                self.lock_key,
                token,
                nx=True,
                ex=self.settings.artifact_cleanup_lease_seconds,
            )
        except Exception:  # noqa: BLE001
            ARTIFACT_CLEANUP.labels("lease_error").inc()
            logger.exception("artifact cleanup lease acquisition failed")
            raise
        if not acquired:
            ARTIFACT_CLEANUP.labels("lease_skipped").inc()
            return 0
        try:
            return await self.run_once()
        finally:
            try:
                await self.runtime.queue.redis.eval(
                    _RELEASE_LOCK_SCRIPT,
                    1,
                    self.lock_key,
                    token,
                )
            except Exception:  # noqa: BLE001
                ARTIFACT_CLEANUP.labels("lease_release_failed").inc()
                logger.exception("artifact cleanup lease release failed")

