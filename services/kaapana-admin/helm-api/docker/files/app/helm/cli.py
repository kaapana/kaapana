"""A command-line tool for the helm module.

Run it from the folder that contains `app`, for example `python -m app.helm.cli status demo project-1`.
"""

import asyncio
import logging
from pathlib import Path
from typing import Annotated

import typer

from app.helm import Helm, HelmError, HelmReleaseState, HelmResult

app = typer.Typer(help="Call the helm module of the Helm API from the terminal.")

Values = Annotated[Path | None, typer.Option("--values", help="A values file for the chart.")]
# The option has no default, so each method of Helm keeps its own time limit and the limits are defined in one place.
Timeout = Annotated[int | None, typer.Option("--timeout", help="Seconds before helm is stopped.")]


def options(**options) -> dict:
    return {name: value for name, value in options.items() if value is not None}


def call(coroutine):
    """Run a call of the helm module. When helm gives no answer, show the error and exit with 1."""
    try:
        return asyncio.run(coroutine)
    except HelmError as error:
        typer.echo(f"Error: {error}", err=True)
        raise typer.Exit(1) from error


def show(result: HelmResult | HelmReleaseState) -> None:
    typer.echo(result.model_dump_json(indent=2))
    if isinstance(result, HelmResult) and not result.ok:
        raise typer.Exit(1)


@app.callback()
def main() -> None:
    # The helm module logs every helm call at INFO, so the user sees the exact command line.
    logging.basicConfig(level=logging.INFO, format="%(message)s")


@app.command()
def install(release: str, chart: Path, namespace: str, values: Values = None, timeout: Timeout = None) -> None:
    """Install a chart as a new release."""
    show(call(Helm().install(release, chart, namespace, **options(values_file=values, timeout_s=timeout))))


@app.command()
def upgrade(release: str, chart: Path, namespace: str, values: Values = None, timeout: Timeout = None) -> None:
    """Upgrade a release. Without --values, the release goes back to the default values of the chart."""
    show(call(Helm().upgrade(release, chart, namespace, **options(values_file=values, timeout_s=timeout))))


@app.command(name="dry-run")
def dry_run(release: str, chart: Path, namespace: str, values: Values = None, timeout: Timeout = None) -> None:
    """Render a chart against the cluster without installing it."""
    show(call(Helm().dry_run(release, chart, namespace, **options(values_file=values, timeout_s=timeout))))


@app.command()
def lint(chart: Path, values: Values = None, timeout: Timeout = None) -> None:
    """Check a chart for errors."""
    show(call(Helm().lint(chart, **options(values_file=values, timeout_s=timeout))))


@app.command()
def uninstall(release: str, namespace: str, timeout: Timeout = None) -> None:
    """Remove a release. A release that does not exist is not an error."""
    show(call(Helm().uninstall(release, namespace, **options(timeout_s=timeout))))


@app.command()
def status(release: str, namespace: str, timeout: Timeout = None) -> None:
    """Show the status of a release."""
    state = call(Helm().status(release, namespace, **options(timeout_s=timeout)))
    if state is None:
        typer.echo(f"The release {release} does not exist in {namespace}.", err=True)
        raise typer.Exit(1)
    show(state)


if __name__ == "__main__":
    app()
