import math
from datetime import timedelta


class ServiceError(Exception):
    pass


class NotFoundError(ServiceError):
    pass


class ConflictError(ServiceError):
    pass


class InvalidChartError(ServiceError):
    pass


class InvalidReleaseError(ServiceError):
    pass


class UpstreamError(ServiceError):
    pass


class StoredChartError(ServiceError):
    def __init__(self, chart_id: str, problem: str):
        super().__init__(f"The stored file of the chart '{chart_id}' cannot be used: {problem}")


class ChartNotFoundError(NotFoundError):
    def __init__(self, chart_id: str):
        super().__init__(f"No chart with the id '{chart_id}' is registered.")


class ChartAlreadyRegisteredError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"A chart with the id '{chart_id}' is already registered.")


class ChartInUseError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"Releases of the chart '{chart_id}' exist. Uninstall them before you unregister it.")


class ChartNotRegisteredError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"No chart with the id '{chart_id}' is registered.")


class ChartChangedError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"The chart '{chart_id}' was unregistered or replaced during the install.")


class ReleaseLimitReachedError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(
            f"The chart '{chart_id}' is not multi_deployable, and the project has a release of it already."
        )


class InstallFailedError(UpstreamError):
    def __init__(self, release_id: object, message: str):
        super().__init__(
            f"The install of the release '{release_id}' failed. Objects of it can exist in the cluster, so the "
            f"release stays stored until you uninstall it.\n{message}"
        )


class InvalidObjectError(InvalidReleaseError):
    def __init__(self, release_id: object, message: str):
        super().__init__(
            f"The install of the release '{release_id}' failed, because Kubernetes does not accept one of its "
            "objects. A parameter has a value that does not fit, or the chart has an error. Other objects of the "
            f"release can exist in the cluster, so the release stays stored until you uninstall it.\n{message}"
        )


class ReleaseNotFoundError(NotFoundError):
    def __init__(self, release_id: object):
        super().__init__(f"No release with the id '{release_id}' exists.")


class InstallRunningError(ConflictError):
    def __init__(self, release_id: object, remaining: timedelta):
        super().__init__(
            f"The install of the release '{release_id}' can still be running. Uninstall the release when the install "
            f"has ended, which is in {math.ceil(remaining.total_seconds())} seconds at the latest."
        )


class UninstallFailedError(UpstreamError):
    def __init__(self, release_id: object, message: str):
        super().__init__(
            f"The uninstall of the release '{release_id}' failed. Objects of it can exist in the cluster, so the "
            f"release stays stored and you can uninstall it again.\n{message}"
        )


class ProjectNotFoundError(ConflictError):
    def __init__(self, project_id: object):
        super().__init__(f"No project with the id '{project_id}' exists.")


class ProjectArchivedError(ConflictError):
    def __init__(self, project_id: object):
        super().__init__(f"The project '{project_id}' is archived.")
