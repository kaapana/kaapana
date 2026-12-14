class ServiceError(Exception):
    pass


class NotFoundError(ServiceError):
    pass


class ConflictError(ServiceError):
    pass


class InvalidChartError(ServiceError):
    pass


class ChartNotFoundError(NotFoundError):
    def __init__(self, chart_id: str):
        super().__init__(f"No chart with the id '{chart_id}' is registered.")


class ChartAlreadyRegisteredError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"A chart with the id '{chart_id}' is already registered.")


class ChartInUseError(ConflictError):
    def __init__(self, chart_id: str):
        super().__init__(f"Releases of the chart '{chart_id}' exist. Uninstall them before you unregister it.")
