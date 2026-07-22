from __future__ import annotations

import hashlib
import json
import uuid

import boto3
from botocore.client import Config

from .platform_config import PlatformSettings


def main() -> None:
    settings = PlatformSettings.load()
    if settings.storage_backend != "s3":
        raise RuntimeError("Object-storage drill requires STORAGE_BACKEND=s3.")
    backup_bucket = f"{settings.s3_bucket}-backup-drill-{uuid.uuid4().hex[:8]}"
    client = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(signature_version="s3v4"),
    )
    client.create_bucket(Bucket=backup_bucket)
    copied: list[str] = []
    try:
        source_objects = [
            item
            for page in client.get_paginator("list_objects_v2").paginate(
                Bucket=settings.s3_bucket
            )
            for item in page.get("Contents", [])
        ]
        if not source_objects:
            raise RuntimeError("Source object bucket is empty.")
        for item in source_objects:
            key = item["Key"]
            client.copy_object(
                Bucket=backup_bucket,
                Key=key,
                CopySource={"Bucket": settings.s3_bucket, "Key": key},
            )
            copied.append(key)
        sample = copied[0]
        source = client.get_object(Bucket=settings.s3_bucket, Key=sample)["Body"].read()
        backup = client.get_object(Bucket=backup_bucket, Key=sample)["Body"].read()
        if hashlib.sha256(source).digest() != hashlib.sha256(backup).digest():
            raise RuntimeError("Object backup checksum mismatch.")
        print(json.dumps({
            "source_bucket": settings.s3_bucket,
            "objects_copied": len(copied),
            "sample_checksum_verified": True,
        }, indent=2))
    finally:
        for offset in range(0, len(copied), 1000):
            batch = copied[offset:offset + 1000]
            if batch:
                client.delete_objects(
                    Bucket=backup_bucket,
                    Delete={"Objects": [{"Key": key} for key in batch]},
                )
        client.delete_bucket(Bucket=backup_bucket)


if __name__ == "__main__":
    main()
