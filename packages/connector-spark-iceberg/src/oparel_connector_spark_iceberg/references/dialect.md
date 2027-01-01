# Spark SQL / Iceberg Dialect Notes

Iceberg primitive types map to Spark SQL types (`long` -> `bigint`, `int` -> `int`, `decimal(p,s)`, `date`, `timestamp`, `string`, `boolean`, `double`).
Tables are addressed as `<catalog>.<namespace>.<table>`.
