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


class ReleaseLimitReachedError(ConflictError):
    def __init__(self, chart_name: str):
        super().__init__(
            f"The chart '{chart_name}' is not multi_deployable, and the project has a release of it already."
        )


class ProjectNotFoundError(ConflictError):
    def __init__(self, project_id: object):
        super().__init__(f"No project with the id '{project_id}' exists.")


class ProjectArchivedError(ConflictError):
    def __init__(self, project_id: object):
        super().__init__(f"The project '{project_id}' is archived.")
