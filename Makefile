# =====================================
# ⚙️  DeployLane - dlane CLI
# =====================================

# ----------------------
# 🔧 Configurable values
# ----------------------

ifneq (,$(wildcard .env))
    include .env
    export $(shell sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' .env)
endif

PYTHON := python3
PACKAGE := deploylane
DIST_DIR := dist
# The package repeats its version here; bump keeps both in step
VERSION_FILE := deploylane/__init__.py

# PyPI settings
PYPI_REPO := https://upload.pypi.org/legacy/
TEST_REPO := https://test.pypi.org/legacy/

# Version extraction from pyproject.toml
VERSION := $(shell sed -n 's/^version = "\([^"]*\)".*/\1/p' pyproject.toml | head -n1)

# ----------------------
# 🎯 Default target
# ----------------------
help:
	@echo ""
	@echo "🧩 DeployLane Build Commands:"
	@echo "  make build        → Build wheel and sdist"
	@echo "  make clean        → Remove temporary build files"
	@echo "  make version      → Show current version"
	@echo "  make publish      → Upload to PyPI"
	@echo "  make testpublish  → Upload to TestPyPI"
	@echo "  make bump         → Bump patch version (auto-increment)"
	@echo "  make release      → Bump version, build, and publish to PyPI"
	@echo ""

# ----------------------
# 🧹 Clean (remove build artifacts)
# ----------------------
clean:
	@echo "🧹 Cleaning build artifacts..."
	rm -rf $(DIST_DIR) build *.egg-info
	@echo "✅ Clean complete."

# ----------------------
# 🔢 Bump version (auto-increment patch, in pyproject.toml and __init__.py)
# ----------------------
bump:
	@echo "🔢 Bumping patch version..."
	@old=$$(sed -n 's/^[[:space:]]*version[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' pyproject.toml | head -n1); \
	if [ -z "$$old" ]; then echo "❌ Version not found in pyproject.toml"; exit 1; fi; \
	new=$$(python3 -c "parts='$$old'.split('.'); parts[-1]=str(int(parts[-1])+1); print('.'.join(parts))"); \
	if ! grep -q "^__version__ = \"$$old\"" $(VERSION_FILE); then \
		echo "❌ $(VERSION_FILE) does not say $$old: fix it by hand before bumping"; exit 1; \
	fi; \
	if [ "$$(uname)" = "Darwin" ]; then \
		sed -i '' -E "s/^([[:space:]]*version[[:space:]]*=[[:space:]]*)\"$$old\"/\1\"$$new\"/" pyproject.toml; \
		sed -i '' -E "s/^(__version__ = )\"$$old\"/\1\"$$new\"/" $(VERSION_FILE); \
	else \
		sed -i -E "s/^([[:space:]]*version[[:space:]]*=[[:space:]]*)\"$$old\"/\1\"$$new\"/" pyproject.toml; \
		sed -i -E "s/^(__version__ = )\"$$old\"/\1\"$$new\"/" $(VERSION_FILE); \
	fi; \
	echo "✅ New version: $$new (pyproject.toml and $(VERSION_FILE))"

# ----------------------
# 🏗️ Build (create wheel and sdist)
# ----------------------
build: clean
	@echo "🏗️  Building $(PACKAGE) (version: $(VERSION))..."
	PIP_CONFIG_FILE=/dev/null $(PYTHON) -m build
	@echo "✅ Build complete. Artifacts in $(DIST_DIR)/"

# ----------------------
# 🚀 Publish (PyPI)
# ----------------------
publish: build
	@echo "🚀 Publishing $(PACKAGE) $(VERSION) to PyPI..."
	$(PYTHON) -m twine upload --repository-url $(PYPI_REPO) $(DIST_DIR)/*
	@echo "✅ Published: https://pypi.org/project/$(PACKAGE)/$(VERSION)/"

# ----------------------
# 🧪 Test Publish (TestPyPI)
# ----------------------
testpublish:
	@echo "🧪 Publishing $(PACKAGE) $(VERSION) to TestPyPI..."
	$(PYTHON) -m twine upload --repository-url $(TEST_REPO) $(DIST_DIR)/*
	@echo "✅ TestPyPI upload complete: https://test.pypi.org/project/$(PACKAGE)/$(VERSION)/"

# ----------------------
# 🔢 Version
# ----------------------
version:
	@echo "📦 Current version: $(VERSION)"

release: bump publish