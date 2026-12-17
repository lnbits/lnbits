import json
from time import time
from typing import Any

from loguru import logger
from sqlalchemy.exc import OperationalError

from lnbits import bolt11
from lnbits.db import SQLITE, Connection


async def m000_create_migrations_table(db: Connection):
    await db.execute("""
    CREATE TABLE IF NOT EXISTS dbversions (
        db TEXT PRIMARY KEY,
        version INT NOT NULL
    )
    """)


async def m001_initial(db: Connection):
    """
    Initial LNbits tables.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            id TEXT PRIMARY KEY,
            email TEXT,
            pass TEXT
        );
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS extensions (
            "user" TEXT NOT NULL,
            extension TEXT NOT NULL,
            active BOOLEAN DEFAULT false,

            UNIQUE ("user", extension)
        );
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS wallets (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            "user" TEXT NOT NULL,
            adminkey TEXT NOT NULL,
            inkey TEXT
        );
    """)
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS apipayments (
            payhash TEXT NOT NULL,
            amount {db.big_int} NOT NULL,
            fee INTEGER NOT NULL DEFAULT 0,
            wallet TEXT NOT NULL,
            pending BOOLEAN NOT NULL,
            memo TEXT,
            time TIMESTAMP NOT NULL DEFAULT {db.timestamp_now},
            UNIQUE (wallet, payhash)
        );
    """)

    await db.execute("""
        CREATE VIEW balances AS
        SELECT wallet, COALESCE(SUM(s), 0) AS balance FROM (
            SELECT wallet, SUM(amount) AS s  -- incoming
            FROM apipayments
            WHERE amount > 0 AND pending = false  -- don't sum pending
            GROUP BY wallet
            UNION ALL
            SELECT wallet, SUM(amount + fee) AS s  -- outgoing, sum fees
            FROM apipayments
            WHERE amount < 0  -- do sum pending
            GROUP BY wallet
        )x
        GROUP BY wallet;
    """)


async def m002_add_fields_to_apipayments(db: Connection):
    """
    Adding fields to apipayments for better accounting,
    and renaming payhash to checking_id since that is what it really is.
    """
    try:
        await db.execute("ALTER TABLE apipayments RENAME COLUMN payhash TO checking_id")
        await db.execute("ALTER TABLE apipayments ADD COLUMN hash TEXT")
        await db.execute("CREATE INDEX by_hash ON apipayments (hash)")
        await db.execute("ALTER TABLE apipayments ADD COLUMN preimage TEXT")
        await db.execute("ALTER TABLE apipayments ADD COLUMN bolt11 TEXT")
        await db.execute("ALTER TABLE apipayments ADD COLUMN extra TEXT")

        result = await db.execute("SELECT * FROM apipayments")
        rows = result.mappings().all()
        for row in rows:
            if not row["memo"] or not row["memo"].startswith("#"):
                continue

            for ext in ["withdraw", "events", "lnticket", "paywall", "tpos"]:
                prefix = f"#{ext} "
                if row["memo"].startswith(prefix):
                    new = row["memo"][len(prefix) :]
                    await db.execute(
                        """
                        UPDATE apipayments SET extra = :extra, memo = :memo1
                        WHERE checking_id = :checking_id AND memo = :memo2
                        """,
                        {
                            "extra": json.dumps({"tag": ext}),
                            "memo1": new,
                            "checking_id": row["checking_id"],
                            "memo2": row["memo"],
                        },
                    )
                    break
    except OperationalError:
        # this is necessary now because it may be the case that this migration will
        # run twice in some environments.
        # catching errors like this won't be necessary in anymore now that we
        # keep track of db versions so no migration ever runs twice.
        pass


async def m003_add_invoice_webhook(db: Connection):
    """
    Special column for webhook endpoints that can be assigned
    to each different invoice.
    """

    await db.execute("ALTER TABLE apipayments ADD COLUMN webhook TEXT")
    await db.execute("ALTER TABLE apipayments ADD COLUMN webhook_status TEXT")


async def m004_ensure_fees_are_always_negative(db: Connection):
    """
    Use abs() so wallet backends don't have to care about the sign of the fees.
    """

    await db.execute("DROP VIEW balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT wallet, COALESCE(SUM(s), 0) AS balance FROM (
            SELECT wallet, SUM(amount) AS s  -- incoming
            FROM apipayments
            WHERE amount > 0 AND pending = false  -- don't sum pending
            GROUP BY wallet
            UNION ALL
            SELECT wallet, SUM(amount - abs(fee)) AS s  -- outgoing, sum fees
            FROM apipayments
            WHERE amount < 0  -- do sum pending
            GROUP BY wallet
        )x
        GROUP BY wallet;
    """)


async def m005_balance_check_balance_notify(db: Connection):
    """
    Keep track of balanceCheck-enabled lnurl-withdrawals to be consumed by an
    LNbits wallet and of balanceNotify URLs supplied by users to empty their wallets.
    """

    await db.execute("""
        CREATE TABLE IF NOT EXISTS balance_check (
          wallet TEXT NOT NULL REFERENCES wallets (id),
          service TEXT NOT NULL,
          url TEXT NOT NULL,

          UNIQUE(wallet, service)
        );
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS balance_notify (
          wallet TEXT NOT NULL REFERENCES wallets (id),
          url TEXT NOT NULL,

          UNIQUE(wallet, url)
        );
    """)


async def m006_add_invoice_expiry_to_apipayments(db: Connection):
    """
    Adds invoice expiry column to apipayments.
    """
    try:
        await db.execute("ALTER TABLE apipayments ADD COLUMN expiry TIMESTAMP")
    except OperationalError:
        pass


async def m007_set_invoice_expiries(db: Connection):
    """
    Precomputes invoice expiry for existing pending incoming payments.
    """
    try:
        result = await db.execute(
            # Timestamp placeholder is safe from SQL injection (not user input)
            f"""
            SELECT bolt11, checking_id
            FROM apipayments
            WHERE pending = true
            AND amount > 0
            AND bolt11 IS NOT NULL
            AND expiry IS NULL
            AND time < {db.timestamp_now}
            """  # noqa: S608
        )
        rows = result.mappings().all()
        if len(rows):
            logger.info(f"Migration: Checking expiry of {len(rows)} invoices")
        for i, (
            payment_request,
            checking_id,
        ) in enumerate(rows):
            try:
                invoice = bolt11.decode(payment_request)
                if invoice.expiry is None:
                    continue

                expiration_date = invoice.date + invoice.expiry
                logger.info(
                    f"Migration: {i+1}/{len(rows)} setting expiry of invoice"
                    f" {invoice.payment_hash} to {expiration_date}"
                )
                await db.execute(
                    # Timestamp placeholder is safe from SQL injection (not user input)
                    f"""
                    UPDATE apipayments SET expiry = {db.timestamp_placeholder('expiry')}
                    WHERE checking_id = :checking_id AND amount > 0
                    """,  # noqa: S608
                    {"expiry": expiration_date, "checking_id": checking_id},
                )
            except Exception as exc:
                logger.debug(exc)
                continue
    except OperationalError:
        # this is necessary now because it may be the case that this migration will
        # run twice in some environments.
        # catching errors like this won't be necessary in anymore now that we
        # keep track of db versions so no migration ever runs twice.
        pass


async def m008_create_admin_settings_table(db: Connection):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            super_user TEXT,
            editable_settings TEXT NOT NULL DEFAULT '{}'
        );
    """)


async def m009_create_tinyurl_table(db: Connection):
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS tiny_url (
          id TEXT PRIMARY KEY,
          url TEXT,
          endless BOOL NOT NULL DEFAULT false,
          wallet TEXT,
          time TIMESTAMP NOT NULL DEFAULT {db.timestamp_now}
        );
    """)


async def m010_create_installed_extensions_table(db: Connection):
    await db.execute("""
        CREATE TABLE IF NOT EXISTS installed_extensions (
            id TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            name TEXT NOT NULL,
            short_description TEXT,
            icon TEXT,
            stars INT NOT NULL DEFAULT 0,
            active BOOLEAN DEFAULT false,
            meta TEXT NOT NULL DEFAULT '{}'
        );
    """)


async def m011_optimize_balances_view(db: Connection):
    """
    Make the calculation of the balance a single aggregation
    over the payments table instead of 2.
    """
    await db.execute("DROP VIEW balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT wallet, SUM(amount - abs(fee)) AS balance
        FROM apipayments
        WHERE (pending = false AND amount > 0) OR amount < 0
        GROUP BY wallet
    """)


async def m012_add_currency_to_wallet(db: Connection):
    await db.execute("""
        ALTER TABLE wallets ADD COLUMN currency TEXT
        """)


async def m013_add_deleted_to_wallets(db: Connection):
    """
    Adds deleted column to wallets.
    """
    try:
        await db.execute(
            "ALTER TABLE wallets ADD COLUMN deleted BOOLEAN NOT NULL DEFAULT false"
        )
    except OperationalError:
        pass


async def m014_set_deleted_wallets(db: Connection):
    """
    Sets deleted column to wallets.
    """
    try:
        result = await db.execute("""
            SELECT *
            FROM wallets
            WHERE user LIKE 'del:%'
            AND adminkey LIKE 'del:%'
            AND inkey LIKE 'del:%'
            """)
        rows = result.mappings().all()

        for row in rows:
            try:
                user = row["user"].split(":")[1]
                adminkey = row["adminkey"].split(":")[1]
                inkey = row["inkey"].split(":")[1]
                await db.execute(
                    """
                    UPDATE wallets SET
                    "user" = :user, adminkey = :adminkey, inkey = :inkey, deleted = true
                    WHERE id = :wallet
                    """,
                    {
                        "user": user,
                        "adminkey": adminkey,
                        "inkey": inkey,
                        "wallet": row.get("id"),
                    },
                )
            except Exception as exc:
                logger.debug(exc)
                continue
    except OperationalError:
        # this is necessary now because it may be the case that this migration will
        # run twice in some environments.
        # catching errors like this won't be necessary in anymore now that we
        # keep track of db versions so no migration ever runs twice.
        pass


async def m015_create_push_notification_subscriptions_table(db: Connection):
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS webpush_subscriptions (
            endpoint TEXT NOT NULL,
            "user" TEXT NOT NULL,
            data TEXT NOT NULL,
            host TEXT NOT NULL,
            timestamp TIMESTAMP NOT NULL DEFAULT {db.timestamp_now},
            PRIMARY KEY (endpoint, "user")
        );
    """)


async def m016_add_username_column_to_accounts(db: Connection):
    """
    Adds username column to accounts.
    """
    try:
        await db.execute("ALTER TABLE accounts ADD COLUMN username TEXT")
        await db.execute("ALTER TABLE accounts ADD COLUMN extra TEXT")
    except OperationalError:
        pass


async def m017_add_timestamp_columns_to_accounts_and_wallets(db: Connection):
    """
    Adds created_at and updated_at column to accounts and wallets.
    """
    try:
        await db.execute(
            "ALTER TABLE accounts "
            f"ADD COLUMN created_at TIMESTAMP DEFAULT {db.timestamp_column_default}"
        )
        await db.execute(
            "ALTER TABLE accounts "
            f"ADD COLUMN updated_at TIMESTAMP DEFAULT {db.timestamp_column_default}"
        )
        await db.execute(
            "ALTER TABLE wallets "
            f"ADD COLUMN created_at TIMESTAMP DEFAULT {db.timestamp_column_default}"
        )
        await db.execute(
            "ALTER TABLE wallets "
            f"ADD COLUMN updated_at TIMESTAMP DEFAULT {db.timestamp_column_default}"
        )

        # # set their wallets created_at with the first payment
        # await db.execute(
        #     """
        #     UPDATE wallets SET created_at = (
        #         SELECT time FROM apipayments
        #         WHERE apipayments.wallet = wallets.id
        #         ORDER BY time ASC LIMIT 1
        #     )
        #  """
        # )

        # # then set their accounts created_at with the wallet
        # await db.execute(
        #     """
        #     UPDATE accounts SET created_at = (
        #         SELECT created_at FROM wallets
        #         WHERE wallets.user = accounts.id
        #         ORDER BY created_at ASC LIMIT 1
        #     )
        #  """
        # )

        # set all to now where they are null
        now = int(time())
        await db.execute(
            # Timestamp placeholder is safe from SQL injection (not user input)
            f"""
            UPDATE wallets SET created_at = {db.timestamp_placeholder('now')}
            WHERE created_at IS NULL
            """,  # noqa: S608
            {"now": now},
        )
        await db.execute(
            # Timestamp placeholder is safe from SQL injection (not user input)
            f"""
            UPDATE accounts SET created_at = {db.timestamp_placeholder('now')}
            WHERE created_at IS NULL
            """,  # noqa: S608
            {"now": now},
        )

    except OperationalError as exc:
        logger.error(f"Migration 17 failed: {exc}")
        pass


async def m018_balances_view_exclude_deleted(db: Connection):
    """
    Make deleted wallets not show up in the balances view.
    """
    await db.execute("DROP VIEW balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT apipayments.wallet,
               SUM(apipayments.amount - ABS(apipayments.fee)) AS balance
        FROM apipayments
        LEFT JOIN wallets ON apipayments.wallet = wallets.id
        WHERE (wallets.deleted = false OR wallets.deleted is NULL)
              AND ((apipayments.pending = false AND apipayments.amount > 0)
              OR apipayments.amount < 0)
        GROUP BY wallet
    """)


async def m019_balances_view_based_on_wallets(db: Connection):
    """
    Make deleted wallets not show up in the balances view.
    Important for querying whole lnbits balances.
    """
    await db.execute("DROP VIEW balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT apipayments.wallet,
               SUM(apipayments.amount - ABS(apipayments.fee)) AS balance
        FROM wallets
        LEFT JOIN apipayments ON apipayments.wallet = wallets.id
        WHERE (wallets.deleted = false OR wallets.deleted is NULL)
              AND ((apipayments.pending = false AND apipayments.amount > 0)
              OR apipayments.amount < 0)
        GROUP BY apipayments.wallet
    """)


async def m020_add_column_column_to_user_extensions(db: Connection):
    """
    Adds extra column to user extensions.
    """
    await db.execute("ALTER TABLE extensions ADD COLUMN extra TEXT")


async def m021_add_success_failed_to_apipayments(db: Connection):
    """
    Adds success and failed columns to apipayments.
    """
    await db.execute("ALTER TABLE apipayments ADD COLUMN status TEXT DEFAULT 'pending'")
    #  set all not pending to success true, failed payments were deleted until now
    await db.execute("UPDATE apipayments SET status = 'success' WHERE NOT pending")

    await db.execute("DROP VIEW balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT apipayments.wallet,
               SUM(apipayments.amount - ABS(apipayments.fee)) AS balance
        FROM wallets
        LEFT JOIN apipayments ON apipayments.wallet = wallets.id
        WHERE (wallets.deleted = false OR wallets.deleted is NULL)
        AND (
            (apipayments.status = 'success' AND apipayments.amount > 0)
            OR (apipayments.status IN ('success', 'pending') AND apipayments.amount < 0)
        )
        GROUP BY apipayments.wallet
    """)


async def m022_add_pubkey_to_accounts(db: Connection):
    """
    Adds pubkey column to accounts.
    """
    try:
        await db.execute("ALTER TABLE accounts ADD COLUMN pubkey TEXT")
    except OperationalError:
        pass


async def m023_add_column_column_to_apipayments(db: Connection):
    """
    renames hash to payment_hash and drops unused index
    """
    await db.execute("DROP INDEX by_hash")
    await db.execute("ALTER TABLE apipayments RENAME COLUMN hash TO payment_hash")
    await db.execute("ALTER TABLE apipayments RENAME COLUMN wallet TO wallet_id")
    await db.execute("ALTER TABLE accounts RENAME COLUMN pass TO password_hash")

    await db.execute("CREATE INDEX by_hash ON apipayments (payment_hash)")


async def m024_drop_pending(db: Connection):
    await db.execute("ALTER TABLE apipayments DROP COLUMN pending")


async def m025_refresh_view(db: Connection):
    await db.execute("DROP VIEW balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT apipayments.wallet_id,
               SUM(apipayments.amount - ABS(apipayments.fee)) AS balance
        FROM wallets
        LEFT JOIN apipayments ON apipayments.wallet_id = wallets.id
        WHERE (wallets.deleted = false OR wallets.deleted is NULL)
        AND (
            (apipayments.status = 'success' AND apipayments.amount > 0)
            OR (apipayments.status IN ('success', 'pending') AND apipayments.amount < 0)
        )
        GROUP BY apipayments.wallet_id
    """)


async def m026_update_payment_table(db: Connection):
    await db.execute("ALTER TABLE apipayments ADD COLUMN tag TEXT")
    await db.execute("ALTER TABLE apipayments ADD COLUMN extension TEXT")
    await db.execute("ALTER TABLE apipayments ADD COLUMN created_at TIMESTAMP")
    await db.execute("ALTER TABLE apipayments ADD COLUMN updated_at TIMESTAMP")


async def m027_update_apipayments_data(db: Connection):
    result = None
    try:
        result = await db.execute("SELECT * FROM apipayments LIMIT 100")
    except Exception as exc:
        logger.warning("Could not select, trying again after cache cleared.")
        logger.debug(exc)
        await db.execute("COMMIT")

    offset = 0
    limit = 1000
    payments: list[dict[Any, Any]] = []
    logger.info("Updating payments")
    while len(payments) > 0 or offset == 0:
        logger.info(f"Updating {offset} to {offset+limit}")

        result = await db.execute(
            # Limit and Offset safe from SQL injection
            # since they are integers and are not user input
            f"""
                SELECT * FROM apipayments
                ORDER BY time LIMIT {int(limit)} OFFSET {int(offset)}
            """  # noqa: S608
        )
        payments = result.mappings().all()
        logger.info(f"Payments count: {len(payments)}")

        for payment in payments:
            tag = None
            created_at = payment.get("time")
            if payment.get("extra"):
                extra = json.loads(str(payment.get("extra")))
                tag = extra.get("tag")
            tsph = db.timestamp_placeholder("created_at")
            await db.execute(
                # Timestamp placeholder is safe from SQL injection (not user input)
                f"""
                UPDATE apipayments
                SET tag = :tag, created_at = {tsph}, updated_at = {tsph}
                WHERE checking_id = :checking_id
                """,  # noqa: S608
                {
                    "tag": tag,
                    "created_at": created_at,
                    "checking_id": payment.get("checking_id"),
                },
            )
        offset += limit
    logger.info("Payments updated")


async def m028_update_settings(db: Connection):

    await db.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            id TEXT PRIMARY KEY,
            value TEXT,
            tag TEXT NOT NULL DEFAULT 'core',

            UNIQUE (id, tag)
        );
    """)

    async def _insert_key_value(id_: str, value: Any):
        await db.execute(
            """
            INSERT INTO system_settings (id, value, tag)
            VALUES (:id, :value, :tag)
            """,
            {"id": id_, "value": json.dumps(value), "tag": "core"},
        )

    row: dict = await db.fetchone("SELECT * FROM settings")
    if row:
        await _insert_key_value("super_user", row["super_user"])
        editable_settings = json.loads(row["editable_settings"])

        for key, value in editable_settings.items():
            await _insert_key_value(key, value)

    await db.execute("drop table settings")


async def m029_create_audit_table(db: Connection):
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS audit (
            component TEXT,
            ip_address TEXT,
            user_id TEXT,
            path TEXT,
            request_type TEXT,
            request_method TEXT,
            request_details TEXT,
            response_code TEXT,
            duration REAL NOT NULL,
            delete_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT {db.timestamp_now}
        );
        """)


async def m030_add_user_api_tokens_column(db: Connection):
    await db.execute("""
        ALTER TABLE accounts ADD COLUMN access_control_list TEXT
        """)


async def m031_add_color_and_icon_to_wallets(db: Connection):
    """
    Adds icon and color columns to wallets.
    """
    await db.execute("ALTER TABLE wallets ADD COLUMN extra TEXT")


async def m032_add_external_id_to_accounts(db: Connection):
    """
    Adds external_id column to accounts.
    Used for external account linking.
    """
    await db.execute("ALTER TABLE accounts ADD COLUMN external_id TEXT")


async def m033_update_payment_table(db: Connection):
    await db.execute("ALTER TABLE apipayments ADD COLUMN fiat_provider TEXT")


async def m034_add_stored_paylinks_to_wallet(db: Connection):
    await db.execute("""
        ALTER TABLE wallets ADD COLUMN stored_paylinks TEXT
        """)


async def m035_add_wallet_type_column(db: Connection):
    await db.execute("""
        ALTER TABLE wallets ADD COLUMN wallet_type TEXT DEFAULT 'lightning'
        """)


async def m036_add_shared_wallet_column(db: Connection):
    await db.execute("""
        ALTER TABLE wallets ADD COLUMN shared_wallet_id TEXT
        """)


async def m037_create_assets_table(db: Connection):
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS assets (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            mime_type TEXT NOT NULL,
            is_public BOOLEAN NOT NULL DEFAULT false,
            name TEXT NOT NULL,
            size_bytes INT NOT NULL,
            thumbnail_base64 TEXT,
            thumbnail {db.blob},
            data {db.blob} NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT {db.timestamp_now}
        );
        """)


async def m038_add_labels_for_payments(db: Connection):
    await db.execute("""
        ALTER TABLE apipayments ADD COLUMN labels TEXT
        """)


async def m039_index_payments(db: Connection):
    indexes = [
        "wallet_id",
        "checking_id",
        "payment_hash",
        "amount",
        "fee",
        "labels",
        "time",
        "status",
        "memo",
        "created_at",
        "updated_at",
    ]
    for index in indexes:
        logger.debug(f"Creating index idx_payments_{index}...")
        await db.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_payments_{index} ON apipayments ({index});
            """)


async def m040_index_wallets(db: Connection):
    indexes = [
        "id",
        "user",
        "deleted",
        "adminkey",
        "inkey",
        "wallet_type",
        "created_at",
        "updated_at",
    ]

    for index in indexes:
        logger.debug(f"Creating index idx_wallets_{index}...")
        await db.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_wallets_{index} ON wallets ("{index}");
            """)


async def m042_index_accounts(db: Connection):
    indexes = [
        "id",
        "email",
        "username",
        "pubkey",
        "external_id",
    ]

    for index in indexes:
        logger.debug(f"Creating index idx_wallets_{index}...")
        await db.execute(f"""
            CREATE INDEX IF NOT EXISTS idx_accounts_{index} ON accounts ("{index}");
            """)


async def m043_add_ui_customization_to_accounts(db: Connection):
    """
    Adds ui_customization column to accounts.
    Used for server side persistence of UI customization settings.
    """
    await db.execute("ALTER TABLE accounts ADD COLUMN ui_customization TEXT")


async def m044_add_activated_to_accounts(db: Connection):
    """
    Adds activated column to accounts.
    Used for account activation status.
    """
    await db.execute("ALTER TABLE accounts ADD COLUMN activated BOOLEAN DEFAULT true")


async def m045_add_external_id_to_payments(db: Connection):
    """
    Adds external_id column to apipayments.
    Used for external payment references.
    """
    await db.execute("ALTER TABLE apipayments ADD COLUMN external_id TEXT")
    logger.debug("Creating index idx_payments_external_id...")
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_payments_external_id
        ON apipayments (external_id);
        """)


async def m046_add_permissions_to_installed_extensions(db: Connection):
    """
    Adds granted permissions to installed extensions.
    """
    await db.execute(
        "ALTER TABLE installed_extensions ADD COLUMN permissions TEXT DEFAULT '[]'"
    )


async def m047_create_wasm_invocations_table(db: Connection):
    """
    Tracks WASM extension invocations for runtime monitoring and controls.
    """
    await db.execute(f"""
        CREATE TABLE IF NOT EXISTS wasm_invocations (
            id TEXT PRIMARY KEY,
            extension_id TEXT NOT NULL,
            export_name TEXT NOT NULL,
            trigger_type TEXT NOT NULL DEFAULT 'unknown',
            status TEXT NOT NULL DEFAULT 'running',
            started_at TIMESTAMP NOT NULL DEFAULT {db.timestamp_now},
            finished_at TIMESTAMP,
            duration_ms INT,
            user_id TEXT,
            wallet_id TEXT,
            request_id TEXT,
            method TEXT,
            path TEXT,
            event_type TEXT,
            payment_hash TEXT,
            checking_id TEXT,
            memory_peak_bytes INT,
            request_bytes INT,
            response_bytes INT,
            host_call_count INT NOT NULL DEFAULT 0,
            http_call_count INT NOT NULL DEFAULT 0,
            storage_call_count INT NOT NULL DEFAULT 0,
            wallet_call_count INT NOT NULL DEFAULT 0,
            error_type TEXT,
            error_message TEXT,
            stop_reason TEXT,
            "context" TEXT NOT NULL DEFAULT '{{}}'
        );
        """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_wasm_invocations_extension_started
        ON wasm_invocations (extension_id, started_at);
        """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_wasm_invocations_status
        ON wasm_invocations (status);
        """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_wasm_invocations_started
        ON wasm_invocations (started_at);
        """)


async def m048_add_wasm_runtime_limits_to_installed_extensions(db: Connection):
    """
    Adds per-extension WASM runtime limit overrides.
    """
    await db.execute(
        "ALTER TABLE installed_extensions "
        "ADD COLUMN wasm_runtime_limits TEXT DEFAULT '{}'"
    )


async def m049_add_permissions_to_user_extensions(db: Connection):
    """
    Adds user-level extension permission grants.
    """
    await db.execute("ALTER TABLE extensions ADD COLUMN permissions TEXT DEFAULT '{}'")


async def m050_add_lightning_address_to_wallets(db: Connection):
    """
    Adds a LUD-16 lightning address local-part to wallets.
    """
    await db.execute("ALTER TABLE wallets ADD COLUMN lightning_address TEXT")
    logger.debug("Creating index idx_wallets_lightning_address...")
    await db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_wallets_lightning_address
        ON wallets (lightning_address);
        """)


async def m051_add_two_factor_to_accounts(db: Connection):
    await db.execute("ALTER TABLE accounts ADD COLUMN two_factor TEXT")


async def m052_core_onchain_wallets(db: Connection):
    """Store onchain setup on wallets and blockchain state on their addresses."""
    for column in (
        "onchain_network TEXT",
        "onchain_meta TEXT NOT NULL DEFAULT '{}'",
        "onchain_config TEXT NOT NULL DEFAULT '{}'",
        "onchain_wallet_kind TEXT",
        "onchain_address_no INTEGER NOT NULL DEFAULT -1",
        "onchain_encrypted_seed TEXT",
        "onchain_sync_lease_until BIGINT NOT NULL DEFAULT 0",
    ):
        await db.execute(f"ALTER TABLE wallets ADD COLUMN {column}")
    await db.execute(f"""
        CREATE TABLE onchain_addresses (
            id TEXT PRIMARY KEY,
            walet_id TEXT NOT NULL,
            address TEXT NOT NULL,
            amount {db.big_int} NOT NULL DEFAULT 0,
            branch_index INTEGER NOT NULL,
            address_index INTEGER NOT NULL,
            note TEXT,
            has_activity BOOLEAN NOT NULL DEFAULT false,
            transactions TEXT NOT NULL DEFAULT '[]',
            utxos TEXT NOT NULL DEFAULT '[]',
            snapshot_checked_at BIGINT NOT NULL DEFAULT 0,
            UNIQUE(walet_id, branch_index, address_index)
        )
    """)


async def m053_balances_view_include_onchain(db: Connection):
    """Include onchain balances in the shared balances view."""
    await db.execute("DROP VIEW IF EXISTS balances")
    await db.execute("""
        CREATE VIEW balances AS
        SELECT apipayments.wallet_id,
               SUM(apipayments.amount - ABS(apipayments.fee)) AS balance
        FROM wallets
        LEFT JOIN apipayments ON apipayments.wallet_id = wallets.id
        WHERE (wallets.deleted = false OR wallets.deleted is NULL)
        AND wallets.wallet_type != 'onchain'
        AND (
            (apipayments.status = 'success' AND apipayments.amount > 0)
            OR (apipayments.status IN ('success', 'pending') AND apipayments.amount < 0)
        )
        GROUP BY apipayments.wallet_id

        UNION ALL

        SELECT wallets.id AS wallet_id, SUM(coins.amount) * 1000 AS balance
        FROM wallets
        INNER JOIN (
            SELECT walet_id, address, MAX(amount) AS amount
            FROM onchain_addresses
            GROUP BY walet_id, address
        ) coins ON coins.walet_id = wallets.id
        WHERE wallets.wallet_type = 'onchain'
        AND (wallets.deleted = false OR wallets.deleted is NULL)
        GROUP BY wallets.id
    """)


async def m054_create_scheduled_jobs(db: Connection):
    """One shared schedule store for core, Python and WASM callbacks."""
    await db.execute("""
        CREATE TABLE scheduled_jobs (
            id TEXT PRIMARY KEY,
            namespace TEXT NOT NULL,
            handler TEXT NOT NULL,
            user_id TEXT,
            cron_expression TEXT NOT NULL,
            timezone TEXT NOT NULL DEFAULT 'UTC',
            payload_json TEXT NOT NULL DEFAULT '{}',
            enabled BOOLEAN NOT NULL DEFAULT true,
            next_run_at BIGINT,
            lease_token TEXT,
            lease_until BIGINT NOT NULL DEFAULT 0
        )
    """)
    await db.execute("""
        CREATE INDEX idx_scheduled_jobs_due ON scheduled_jobs (enabled, next_run_at)
    """)


async def m055_create_scheduled_job_runs(db: Connection):
    # No foreign key: history survives deletion of its job until retention expires.
    await db.execute("""
        CREATE TABLE scheduled_job_runs (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            namespace TEXT NOT NULL,
            user_id TEXT,
            handler TEXT NOT NULL,
            scope TEXT NOT NULL,
            timezone TEXT NOT NULL,
            scheduled_at BIGINT,
            started_at DOUBLE PRECISION NOT NULL,
            finished_at DOUBLE PRECISION,
            status TEXT NOT NULL,
            error_summary TEXT,
            lease_token TEXT NOT NULL
        )
    """)
    await db.execute("""
        CREATE INDEX idx_scheduled_job_runs_job
        ON scheduled_job_runs (job_id, started_at DESC, id DESC)
    """)
    await db.execute("""
        CREATE INDEX idx_scheduled_job_runs_status
        ON scheduled_job_runs (status, started_at)
    """)


async def m056_disable_public_registration(db: Connection):
    # Only initialise this field for existing admin settings. An otherwise empty
    # settings table must stay empty so first-start superuser setup still runs.
    await db.execute("""
        INSERT INTO system_settings (id, value, tag)
        SELECT 'lnbits_allow_new_accounts', 'false', 'core'
        WHERE EXISTS (
            SELECT 1 FROM system_settings WHERE id = 'super_user' AND tag = 'core'
        )
        ON CONFLICT (id, tag) DO UPDATE SET value = 'false'
    """)
    await db.execute("""
        UPDATE system_settings SET value = 'false'
        WHERE id = 'lnbits_allow_new_accounts' AND tag = 'core'
    """)
    # Apply the one-time reset before first-start settings are persisted, too.
    from lnbits.settings import settings

    settings.lnbits_allow_new_accounts = False


async def m057_add_payment_extension_context(db: Connection):
    # Keep trusted invoice routing separate from externally supplied extra data.
    await db.execute("ALTER TABLE apipayments ADD COLUMN extension_context TEXT")


async def m058_clear_extensions_reviews_url(db: Connection):
    # Preserve first-start superuser setup when no admin settings exist yet.
    await db.execute("""
        INSERT INTO system_settings (id, value, tag)
        SELECT 'lnbits_extensions_reviews_url', '""', 'core'
        WHERE EXISTS (
            SELECT 1 FROM system_settings WHERE id = 'super_user' AND tag = 'core'
        )
        ON CONFLICT (id, tag) DO UPDATE SET value = '""'
    """)
    await db.execute("""
        UPDATE system_settings SET value = '""'
        WHERE id = 'lnbits_extensions_reviews_url' AND tag = 'core'
    """)
    # Apply the one-time reset before first-start settings are persisted, too.
    from lnbits.settings import settings

    settings.lnbits_extensions_reviews_url = ""


async def m059_add_admin_extension_access(db: Connection):
    await db.execute("""
        ALTER TABLE extensions ADD COLUMN admin_access_granted
        BOOLEAN NOT NULL DEFAULT false
    """)
    await db.execute("ALTER TABLE extensions ADD COLUMN owner_id TEXT")
    await db.execute("""
        CREATE INDEX idx_extensions_admin_access ON extensions (extension)
        WHERE admin_access_granted
    """)
    await db.execute("""
        CREATE UNIQUE INDEX idx_extensions_owner_id
        ON extensions (extension, owner_id)
    """)


async def m060_add_asset_extension(db: Connection):
    # Each DDL statement can commit before the migration version is recorded.
    if db.type == SQLITE:
        query = "SELECT name FROM pragma_table_info('assets') WHERE name = 'ext_id'"
    else:
        query = """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'assets'
            AND column_name = 'ext_id'
        """
    if await db.fetchone(query) is None:
        await db.execute("ALTER TABLE assets ADD COLUMN ext_id TEXT DEFAULT NULL")
    await db.execute("""
        CREATE INDEX IF NOT EXISTS idx_assets_user_ext ON assets (user_id, ext_id)
    """)
