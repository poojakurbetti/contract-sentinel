# Releasing to PyPI

ContractSentinel is published as **`contract-sentinel`** on PyPI (`pip install contract-sentinel`,
command `contractsentinel`). Releases use PyPI **trusted publishing**: GitHub Actions
proves its identity to PyPI with a short-lived OpenID Connect token, so no PyPI password
or API token is stored anywhere.

## One-time setup

1. **PyPI account.** Sign in at <https://pypi.org> (turn on two-factor authentication;
   PyPI requires it for publishing).
2. **Pending trusted publisher.** On PyPI, open *Your account → Publishing* and add a
   *pending publisher* for GitHub with:
   - PyPI project name: `contract-sentinel`
   - Owner: `poojakurbetti`
   - Repository name: `contract-sentinel`
   - Workflow name: `release.yml`
   - Environment name: `pypi`

   A pending publisher reserves the name until the first upload creates the project.
3. **GitHub environment.** In the repository, open *Settings → Environments → New
   environment* and name it `pypi`. Optionally add yourself as a required reviewer, so
   every release waits for your approval before it uploads.

## Every release

1. Update `version` in `pyproject.toml` and `__version__` in
   `src/contractsentinel/__init__.py` (for example `0.2.0`), and commit.
2. On GitHub, create a release with the tag `v0.2.0` and publish it.
3. The `release` workflow then:
   - checks that the tag matches the version in `pyproject.toml`;
   - builds the sdist and the wheel and runs `twine check --strict` on them;
   - installs the wheel in a clean virtual environment and smoke-tests the CLI;
   - uploads to PyPI through trusted publishing (after your approval, if you set one).

You can also run the workflow by hand (*Actions → release → Run workflow*): it builds
and checks everything but skips the upload, which makes it a safe dry run.

## Check a build locally

```bash
pip install build twine
python -m build
python -m twine check --strict dist/*
```
