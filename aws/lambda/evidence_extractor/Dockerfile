# Evidence-extractor Lambda as a container image: Tesseract OCR + Poppler (pdfimages) + the ifta package.
# Build from the REPOSITORY ROOT (aws/deploy.sh does this):
#   docker build -f aws/lambda/evidence_extractor/Dockerfile -t ifta-evidence-ocr .
FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng poppler-utils \
 && rm -rf /var/lib/apt/lists/*

# one Tesseract thread per process: local_ocr already runs cells in a thread pool
ENV OMP_THREAD_LIMIT=1 PYTHONDONTWRITEBYTECODE=1 LAMBDA_TASK_ROOT=/var/task
WORKDIR /var/task

RUN pip install --no-cache-dir awslambdaric boto3 numpy opencv-python-headless pytesseract

# the ifta package itself; --no-deps: the OCR/ingest modules only need what is installed above
COPY pyproject.toml /tmp/ifta/pyproject.toml
COPY src /tmp/ifta/src
RUN pip install --no-cache-dir --no-deps /tmp/ifta && rm -rf /tmp/ifta

COPY aws/lambda/evidence_extractor/app.py /var/task/app.py

ENTRYPOINT ["python", "-m", "awslambdaric"]
CMD ["app.handler"]
