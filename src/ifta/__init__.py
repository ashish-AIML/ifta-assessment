"""IFTA evidence extraction, normalisation, data-quality and anomaly-detection package.

The same code runs locally (``python -m ifta.pipeline``) and inside AWS Glue / Lambda.
Only the *storage* (local folder vs S3) and *OCR engine* (Tesseract vs Amazon Textract)
change between the two modes.
"""
__version__ = "1.0.0"
