import json
import shutil
from pathlib import Path
from uuid import UUID

from sqlalchemy.exc import NoResultFound
from v1.routers.dependencies import repository_service
from v1.services import dispatch
from v1.services.content_install import reserve_location, uninstall_content
from v1.services.content_update import apply_content_changes
from v1.services.database import crud, database, models
from v1.services.database.exceptions import NotSupportedExtensionStateTransition
from v1.services.logger import get_logger
from v1.services.oci.exceptions import ManifestMismatchError
from v1.services.oci.models import ExtensionManifest

logger = get_logger(__name__)


async def install_extension_background_task(
    extension_id: UUID,
):
    logger.info(f"Installing extension with id {extension_id} in background task")
    async with database.async_session() as db:
        #### PULLING EXTENSION ####
        try:
            db_extension = await crud.update_extension(
                db, extension_id=extension_id, status=models.ExtensionStatus.PULLING
            )
        except NotSupportedExtensionStateTransition:
            logger.warning(f"Cannot change status of extension with id {extension_id} to pulling. Cancel installation!")
            return
        except NoResultFound:
            logger.warning(f"Extension with id {extension_id} not found. Cancel installation.")
            return
        db_repository = await crud.get_registered_repository(db, db_extension.repository_id)
        if not db_repository:
            logger.warning("Repository not found. Cancel installation.")
            await crud.update_extension(
                db,
                extension_id=extension_id,
                status=models.ExtensionStatus.PULLING_FAILED,
            )
            return

        async with repository_service(db_repository) as oci:
            try:
                extension_path = await oci.pull_extension(tag=db_extension.tag)
            except Exception as e:
                logger.error("Failed to pull extension '%s': %s", db_extension.tag, e, exc_info=True)
                await crud.update_extension(
                    db,
                    extension_id=extension_id,
                    status=models.ExtensionStatus.PULLING_FAILED,
                )
                raise

            #### INSTALLING CONTENT ####
            db_extension = await crud.update_extension(
                db, extension_id=extension_id, status=models.ExtensionStatus.INSTALLING
            )
            try:
                with open(extension_path / "extension_manifest.json") as f:
                    extension_manifest = ExtensionManifest(**json.load(f)).model_dump(mode="json")
                if extension_manifest != db_extension.manifest:
                    raise ManifestMismatchError(
                        f"Manifest mismatch for '{db_extension.tag}': the pulled manifest differs from the stored manifest"
                    )

                content_exceptions = []

                for content in db_extension.contents:
                    #### INSTALLING CONTENT ####
                    if content.status == models.ContentStatus.INSTALLED:
                        logger.info(
                            f"Content with id {content.id} and name {content.name} is already in status {content.status}"
                        )
                        continue
                    content = await crud.update_content(
                        db,
                        content_id=content.id,
                        status=models.ContentStatus.INSTALLING,
                    )
                    try:
                        content_to_install = dispatch.Content(
                            name=content.name,
                            content_type=content.content_type,
                            path=extension_path / content.name,
                            extension_id=extension_manifest["id"],
                            extension_name=extension_manifest["name"],
                            extension_version=extension_manifest["version"],
                        )
                        content_to_install.location = await reserve_location(db, content.id, content_to_install)
                        result = await dispatch.dispatcher.install_content(content_to_install)

                        await crud.update_content(
                            db,
                            content_id=content.id,
                            status=models.ContentStatus.INSTALLED,
                            location=result.location,
                            applied_version=extension_manifest["version"],
                        )
                    except Exception as e:
                        logger.error("Failed to install content '%s': %s", content.name, e, exc_info=True)
                        await crud.update_content(
                            db,
                            content_id=content.id,
                            status=models.ContentStatus.INSTALLATION_FAILED,
                        )
                        content_exceptions.append(e)

            except Exception as e:
                logger.error(
                    "Unexpected error during installation of extension '%s': %s", db_extension.tag, e, exc_info=True
                )
                await crud.update_extension(
                    db,
                    extension_id=extension_id,
                    status=models.ExtensionStatus.INSTALLATION_FAILED,
                )
                shutil.rmtree(Path(extension_path))
                raise

            if content_exceptions:
                logger.error(
                    "%d content(s) failed to install for extension '%s'",
                    len(content_exceptions),
                    db_extension.tag,
                )
                await crud.update_extension(
                    db,
                    extension_id=extension_id,
                    status=models.ExtensionStatus.INSTALLATION_FAILED,
                )
                shutil.rmtree(Path(extension_path))
                raise ExceptionGroup(
                    "One or more content installations failed",
                    content_exceptions,
                )

            db_extension = await crud.update_extension(
                db, extension_id=extension_id, status=models.ExtensionStatus.INSTALLED
            )

    shutil.rmtree(Path(extension_path))


async def update_extension_background_task(
    extension_id: UUID,
):
    logger.info(f"Updating extension with id {extension_id} in background task")
    async with database.async_session() as db:
        db_extension = await crud.get_extension(db, extension_id=extension_id)
        if not db_extension or db_extension.status != models.ExtensionStatus.UPDATING:
            logger.warning(f"Extension with id {extension_id} is not being updated. Cancel update.")
            return
        pending_update = db_extension.pending_update
        assert pending_update is not None
        target = ExtensionManifest(**pending_update["manifest"])

        db_repository = await crud.get_registered_repository(db, UUID(pending_update["repository_id"]))
        if not db_repository:
            logger.warning("Repository not found. Cancel update.")
            await crud.update_extension(db, extension_id=extension_id, status=models.ExtensionStatus.UPDATE_FAILED)
            return

        async with repository_service(db_repository) as service:
            try:
                extension_path = await service.pull_extension(tag=pending_update["tag"])
            except Exception as e:
                logger.error("Failed to pull extension '%s': %s", pending_update["tag"], e, exc_info=True)
                await crud.update_extension(db, extension_id=extension_id, status=models.ExtensionStatus.UPDATE_FAILED)
                raise

        try:
            with open(extension_path / "extension_manifest.json") as f:
                pulled_manifest = ExtensionManifest(**json.load(f)).model_dump(mode="json")
            if pulled_manifest != pending_update["manifest"]:
                raise ManifestMismatchError(
                    f"Manifest mismatch for '{pending_update['tag']}': the pulled manifest differs from the stored manifest"
                )
            await apply_content_changes(db, db_extension, target, extension_path)
        except Exception as e:
            logger.error("Failed to update extension '%s': %s", pending_update["tag"], e, exc_info=True)
            await crud.update_extension(db, extension_id=extension_id, status=models.ExtensionStatus.UPDATE_FAILED)
            raise
        finally:
            shutil.rmtree(Path(extension_path))

        await crud.complete_extension_update(db, extension_id=extension_id)


async def uninstall_extension_background_task(
    extension_id: UUID,
):
    logger.info(f"Uninstalling extension with id {extension_id} in background task")

    async with database.async_session() as db:
        db_extension = await crud.get_extension(db, extension_id=extension_id)
        if not db_extension:
            logger.warning("Extension not found. Cancel uninstallation!")
            return

        #### UNINSTALLING CONTENT ####
        try:
            content_exceptions = []

            for content in db_extension.contents:
                #### UNINSTALLING CONTENT ####
                if content.status == models.ContentStatus.UNINSTALLED:
                    logger.info(
                        f"Content with id {content.id} and name {content.name} is already in status {content.status}"
                    )
                    continue

                try:
                    content = await crud.update_content(
                        db,
                        content_id=content.id,
                        status=models.ContentStatus.UNINSTALLING,
                    )
                    await uninstall_content(
                        db,
                        content.id,
                        dispatch.Content(
                            name=content.name,
                            content_type=content.content_type,
                            location=content.location,
                            extension_id=db_extension.manifest["id"],
                        ),
                    )

                    await crud.update_content(
                        db,
                        content_id=content.id,
                        status=models.ContentStatus.UNINSTALLED,
                    )
                except Exception as e:
                    logger.error("Failed to uninstall content '%s': %s", content.name, e, exc_info=True)
                    await crud.update_content(
                        db,
                        content_id=content.id,
                        status=models.ContentStatus.UNINSTALLATION_FAILED,
                    )
                    content_exceptions.append(e)

        except Exception as e:
            logger.error(
                "Unexpected error during uninstallation of extension id=%s: %s", extension_id, e, exc_info=True
            )
            await crud.update_extension(
                db,
                extension_id=extension_id,
                status=models.ExtensionStatus.UNINSTALLING_FAILED,
            )
            raise

        if content_exceptions:
            logger.error(
                "%d content(s) failed to uninstall for extension id=%s",
                len(content_exceptions),
                extension_id,
            )
            await crud.update_extension(
                db,
                extension_id=extension_id,
                status=models.ExtensionStatus.UNINSTALLING_FAILED,
            )
            raise ExceptionGroup(
                "One or more content uninstallations failed",
                content_exceptions,
            )

        try:
            await crud.delete_extension(db, extension_id=extension_id)
        except Exception:
            logger.error("Failed to delete uninstalled extension id=%s", extension_id, exc_info=True)
            try:
                await crud.update_extension(
                    db,
                    extension_id=extension_id,
                    status=models.ExtensionStatus.UNINSTALLING_FAILED,
                )
            except (NoResultFound, NotSupportedExtensionStateTransition):
                pass
            raise
