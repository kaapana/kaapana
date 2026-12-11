from build_cli.migrate_env import main, migrate


def migrated(*lines: str) -> list[str]:
    text, _ = migrate("".join(f"{line}\n" for line in lines))
    return text.splitlines()


def test_renames_keep_the_value_in_the_new_meaning():
    assert migrated("ENABLE_LINTING=false", "NO_LOGIN=true", "SKIP_PLATFORM_IMAGES_TARBALL=true") == [
        "LINT_CHARTS=false",
        "REGISTRY_LOGIN=false",
        "EXPORT_PLATFORM_IMAGES_TARBALL=false",
    ]
    assert migrated("NO_LOGIN=false") == ["REGISTRY_LOGIN=true"]


def test_modes_expand_to_their_steps():
    assert migrated("BUILD_ONLY=true") == ["PUSH=false"]
    assert migrated("ONLY_CHARTS=true") == ["BUILD_CONTAINERS=false"]
    assert migrated("LINT_ONLY=true") == [
        "LINT_CHARTS_STRICT=true",
        "PACKAGE_CHARTS=false",
        "BUILD_CONTAINERS=false",
        "PUSH=false",
    ]
    assert migrated("SCAN_ONLY=true") == [
        "LINT_CHARTS=false",
        "PACKAGE_CHARTS=false",
        "BUILD_CONTAINERS=false",
        "PUSH=false",
    ]


def test_modes_that_are_off_are_dropped_because_it_is_the_default():
    assert migrated("LOG_LEVEL=INFO", "BUILD_ONLY=false", "ONLY_CHARTS=0") == ["LOG_LEVEL=INFO"]


def test_overlapping_modes_set_each_step_once_at_the_first_old_line():
    assert migrated("A=1", "BUILD_ONLY=true", "B=2", "LINT_ONLY=true") == [
        "A=1",
        "PUSH=false",
        "B=2",
        "LINT_CHARTS_STRICT=true",
        "PACKAGE_CHARTS=false",
        "BUILD_CONTAINERS=false",
    ]


def test_lint_only_without_linting_is_not_strict():
    assert migrated("LINT_ONLY=true", "ENABLE_LINTING=false") == [
        "PACKAGE_CHARTS=false",
        "BUILD_CONTAINERS=false",
        "PUSH=false",
        "LINT_CHARTS=false",
    ]


def test_lint_only_next_to_an_existing_lint_charts_false_is_not_strict():
    text, report = migrate("LINT_CHARTS=false\nLINT_ONLY=true\n")

    assert "LINT_CHARTS_STRICT" not in text
    assert text.splitlines() == ["LINT_CHARTS=false", "PACKAGE_CHARTS=false", "BUILD_CONTAINERS=false", "PUSH=false"]
    assert "LINT_ONLY would set LINT_CHARTS_STRICT" in report[0]


def test_keeps_crlf_line_endings():
    text, _ = migrate("A=1\r\nBUILD_ONLY=true\r\nB=2\r\n")

    assert text == "A=1\r\nPUSH=false\r\nB=2\r\n"


def test_a_mode_wins_over_a_conflicting_rename():
    text, report = migrate("SCAN_ONLY=true\nENABLE_LINTING=true\n")

    assert "LINT_CHARTS=true" not in text
    assert "LINT_CHARTS=false" in text
    assert "ENABLE_LINTING" in report[0]


def test_keeps_other_lines_comments_export_and_quoted_values():
    assert migrated("# BUILD_ONLY=true", "export BUILD_ONLY='true'", "  NO_LOGIN=yes # local") == [
        "# BUILD_ONLY=true",
        "export PUSH=false",
        "  REGISTRY_LOGIN=false",
    ]


def test_unreadable_values_are_reported_and_kept():
    text, report = migrate("BUILD_ONLY=maybe\n")

    assert text == "BUILD_ONLY=maybe\n"
    assert "BUILD_ONLY" in report[0]


def test_an_existing_new_variable_is_not_overwritten():
    text, report = migrate("PUSH=true\nBUILD_ONLY=true\n")

    assert text == "PUSH=true\n"
    assert "PUSH is already set" in report[0]


def test_migrating_twice_changes_nothing():
    once, _ = migrate("BUILD_ONLY=true\nLINT_ONLY=true\nNO_LOGIN=true\n")

    assert migrate(once) == (once, [])


def test_dry_run_writes_nothing(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("BUILD_ONLY=true\n")

    assert main([str(env)]) == 0

    assert env.read_text() == "BUILD_ONLY=true\n"
    assert not (tmp_path / ".env.bak").exists()
    assert "+PUSH=false" in capsys.readouterr().out


def test_write_keeps_a_backup(tmp_path):
    env = tmp_path / ".env"
    env.write_text("BUILD_ONLY=true\n")

    assert main([str(env), "--write"]) == 0

    assert env.read_text() == "PUSH=false\n"
    assert (tmp_path / ".env.bak").read_text() == "BUILD_ONLY=true\n"
    assert main([str(env), "--write"]) == 0


def test_write_does_not_overwrite_an_existing_backup(tmp_path):
    env = tmp_path / ".env"
    env.write_text("BUILD_ONLY=true\n")
    (tmp_path / ".env.bak").write_text("older\n")

    assert main([str(env), "--write"]) == 1

    assert env.read_text() == "BUILD_ONLY=true\n"
    assert (tmp_path / ".env.bak").read_text() == "older\n"
