from fastapi import HTTPException, status


class NotImplementedYet(HTTPException):
    def __init__(self) -> None:
        super().__init__(status.HTTP_501_NOT_IMPLEMENTED, "This route is not implemented yet.")
