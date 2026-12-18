"""Read a stored SES MIME message only after SNS authentication."""

import logging
import os
from contextlib import closing

from escalated.conf import get_setting

MAX_BYTES = 40 * 1024 * 1024


class StoredMessageError(RuntimeError):
    """SNS should retry this delivery instead of recording a blank ticket."""


def _option(name, fallback=""):
    key = "SES_S3_" + name
    value = get_setting(key) or os.getenv("ESCALATED_" + key)
    return value or (os.getenv(fallback) if fallback else None)


def _client():
    key = _option("KEY", "AWS_ACCESS_KEY_ID")
    secret = _option("SECRET", "AWS_SECRET_ACCESS_KEY")
    if not key or not secret:
        raise StoredMessageError("Missing SES S3 credentials.")
    try:
        import boto3
        from botocore.config import Config
    except ImportError as exc:
        raise StoredMessageError("Install the ses-s3 extra to read stored mail.") from exc
    return boto3.client(
        "s3",
        region_name=_option("REGION") or get_setting("SES_REGION") or "us-east-1",
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        aws_session_token=_option("SESSION_TOKEN", "AWS_SESSION_TOKEN"),
        config=Config(
            signature_version="s3v4",
            ignore_configured_endpoint_urls=True,
            connect_timeout=5,
            read_timeout=30,
            retries={"total_max_attempts": 1},
        ),
    )


def read_message(action):
    bucket = _option("BUCKET")
    if not bucket or bucket != action.get("bucketName"):
        logging.getLogger("escalated").warning("Ignoring SES storage outside the configured S3 bucket.")
        return None
    key = action.get("objectKey")
    if not isinstance(key, str) or not key:
        raise StoredMessageError("Missing SES object key.")
    try:
        result = _client().get_object(Bucket=bucket, Key=key)
        with closing(result["Body"]) as stream:
            size = result.get("ContentLength")
            if result["ResponseMetadata"]["HTTPStatusCode"] != 200 or (size is not None and size > MAX_BYTES):
                raise StoredMessageError("Unexpected S3 response.")
            data = bytearray()
            while chunk := stream.read(65536):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise StoredMessageError("Stored message exceeds 40 MiB.")
                data.extend(chunk)
            if not data or (size is not None and size != len(data)):
                raise StoredMessageError("Empty or incomplete stored message.")
            return bytes(data)
    except StoredMessageError:
        raise
    except Exception as exc:
        raise StoredMessageError("Failed to read stored SES message.") from exc
