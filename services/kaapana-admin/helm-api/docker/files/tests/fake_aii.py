from uuid import UUID

from app.aii import AiiError, AiiProject

NAMESPACE = "site-a-project-12345678"
PROJECT = AiiProject(
    name="lung-ct", short_id="12345678", namespace=NAMESPACE, bucket="project-12345678", is_archived=False
)


class FakeAii:
    """This class stands in for AII in the tests of the code that calls it.

    Every project exists by default and has the data of PROJECT. A test that needs another answer sets it in
    `projects`. The value None means that AII does not know the project. A test can also set an error in `error`.
    """

    def __init__(self) -> None:
        self.projects: dict[UUID, AiiProject | None] = {}
        self.error: AiiError | None = None

    async def get_project(self, project_id: UUID) -> AiiProject | None:
        if self.error:
            raise self.error
        return self.projects.get(project_id, PROJECT)
