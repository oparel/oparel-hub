"""Apache Spark / Iceberg lakehouse metadata & observe connector for Oparel."""

from oparel_connector_spark_iceberg.connector import SparkIcebergConnector, create_connector

__all__ = ["SparkIcebergConnector", "create_connector"]
