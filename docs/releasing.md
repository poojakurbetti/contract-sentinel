# Releasing to PyPI

ContractSentinel is published in two places on every release:

- **PyPI** as **`contract-sentinel`** (`pip install contract-sentinel`, command
  `contractsentinel`), using PyPI **trusted publishing**: GitHub Actions proves its
  identity to PyPI with a short-lived OpenID Connect token, so no PyPI password or API
  token is stored anywhere;
- **GitHub Container Registry** as **`ghcr.io/poojakurbetti/contract-sentinel`**, for
  amd64 and arm64, using the workflow's built-in `GITHUB_TOKEN` (no setup needed).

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
4. **After the first release only: make the image public.** Open your GitHub profile →
   *Packages* → `contract-sentinel` → *Package settings* → *Change visibility* → *Public*.
   (Skip this if the package page already says *Public*.)

## Every release

1. Update `version` in `pyproject.toml` and `__version__` in
   `src/contractsentinel/__init__.py` (for example `0.2.0`), and commit.
2. On GitHub, create a release with the tag `v0.2.0` and publish it.
3. The `release` workflow then:
   - checks that the tag matches the version in `pyproject.toml`;
   - builds the sdist and the wheel and runs `twine check --strict` on them;
   - installs the wheel in a clean virtual environment and smoke-tests the CLI;
   - uploads to PyPI through trusted publishing (after your approval, if you set one);
   - builds the Docker image, smoke-tests it, and pushes `0.2.0`, `0.2` and `latest`
     tags to ghcr.io for amd64 and arm64 (a pre-release does not move `latest`).

You can also run the workflow by hand (*Actions → release → Run workflow*): it builds
and checks everything but skips the upload, which makes it a safe dry run.

## Check that a release worked

```bash
pip install contract-sentinel==0.2.0 && contractsentinel --version
docker run --rm ghcr.io/poojakurbetti/contract-sentinel:0.2.0 --version
```

## Check a build locally

```bash
pip install build twine
python -m build
python -m twine check --strict dist/*
```
