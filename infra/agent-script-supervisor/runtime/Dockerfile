# Script runtime (E27 + engineering/office workbench): a fixed bootstrap over
# Python 3.11 with scientific, CAD, and office document libraries. The supervisor
# runs it by pinned image ID from its allowlist, read-only, without network,
# under gVisor (runsc).
FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    fonts-dejavu-core fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    numpy \
    scipy \
    sympy \
    pandas \
    openpyxl \
    tabulate \
    pyyaml \
    python-docx \
    reportlab \
    pypdf \
    pymupdf \
    ezdxf \
    matplotlib \
    pillow

COPY bootstrap.py /opt/aiw/bootstrap.py
USER 65534:65534
ENTRYPOINT ["python", "-I", "/opt/aiw/bootstrap.py"]
