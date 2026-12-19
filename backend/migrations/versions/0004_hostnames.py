"""Names reported by hostname lookups, per source, and when each device was last looked up."""

from alembic import op

revision = "0004"
down_revision = "0003"

STATEMENTS = [
    "ALTER TABLE devices ADD COLUMN names_checked_at FLOAT",
    "CREATE TABLE device_hostnames (\n\tid VARCHAR NOT NULL, \n\tdevice_id VARCHAR NOT NULL, \n\tsource VARCHAR NOT NULL, \n\tname VARCHAR NOT NULL, \n\tfirst_seen FLOAT NOT NULL, \n\tlast_seen FLOAT NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (device_id, source, name), \n\tFOREIGN KEY(device_id) REFERENCES devices (id)\n)",
    "CREATE INDEX ix_device_hostnames_device_id ON device_hostnames (device_id)",
]


def upgrade():
    for statement in STATEMENTS:
        op.get_bind().exec_driver_sql(statement)


def downgrade():
    raise RuntimeError("Restore a verified backup; destructive downgrade is unsupported")
