# STANDARD runtime image (ADR-0030; confinement step 2, 2026-12-05). The runtime for components that declare no
# `runtime.profile`: they used to run as subprocesses INSIDE the runtime manager (root, Docker socket reachable).
# The launcher (patch 135) places them here instead. Driver code is MOUNTED at /drivers (read-only); the platform SDK
# is installed from an exact components commit (requirements.txt). Python and libraries match what those components used in the runtime manager, so behaviour is
# unchanged: python 3.11, h3 4.5.0, PyYAML 6.0.3 (the SDK's only dependency).
FROM python:3.11-slim
COPY requirements.txt /runtime/requirements.txt
RUN pip install --no-cache-dir -r /runtime/requirements.txt
WORKDIR /drivers
ENV PYTHONPATH=/drivers PYTHONUNBUFFERED=1
