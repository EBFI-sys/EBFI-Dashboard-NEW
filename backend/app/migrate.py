"""Small in-place schema upgrades. `create_all` adds new tables but not new columns of existing ones."""
from sqlalchemy import text
from sqlalchemy.engine import Engine

STEPS = [
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS sp_folder VARCHAR(200)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS sp_folder_id VARCHAR(100)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS sp_folder_url TEXT",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS sp_error TEXT",
    "ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS sp_file_id VARCHAR(100)",
    "ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS sp_file_url TEXT",
    "ALTER TABLE inspector_invoices ADD COLUMN IF NOT EXISTS sp_file_id VARCHAR(100)",
    "ALTER TABLE inspector_invoices ADD COLUMN IF NOT EXISTS sp_file_url TEXT",
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS address TEXT",
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS wht BOOLEAN NOT NULL DEFAULT false",
    "ALTER TABLE job_lines ADD COLUMN IF NOT EXISTS snap_wht NUMERIC(12, 4)",
    "UPDATE jobs SET status = 'Завершен' WHERE status = 'Сдан'",
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS color VARCHAR(9)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS color VARCHAR(9)",
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS job_code VARCHAR(4)",
    "ALTER TABLE requests ADD COLUMN IF NOT EXISTS inspector_ids JSON",
    "ALTER TABLE job_lines ADD COLUMN IF NOT EXISTS grp INTEGER",
    "ALTER TABLE job_lines ADD COLUMN IF NOT EXISTS vendor VARCHAR(300)",
    "ALTER TABLE job_lines ADD COLUMN IF NOT EXISTS inspector_currency VARCHAR(3)",
    "ALTER TABLE job_lines ADD COLUMN IF NOT EXISTS snap_fx_insp NUMERIC(12, 4)",
    # one group per inspector on a job (older data had one line per inspector and month)
    """UPDATE job_lines jl SET grp = s.rn FROM (
         SELECT id, dense_rank() OVER (PARTITION BY job_id ORDER BY coalesce(inspector_id, 0)) AS rn FROM job_lines
       ) s WHERE jl.id = s.id AND jl.grp IS NULL""",
    "ALTER TABLE job_lines ALTER COLUMN grp SET DEFAULT 1",
    # the request inspector becomes the first of the CV list
    """UPDATE requests SET inspector_ids = json_build_array(inspector_id)
       WHERE inspector_id IS NOT NULL AND inspector_ids IS NULL""",
    # «CV отправлены» is no longer a separate status
    "UPDATE requests SET status = 'В процессе' WHERE status = 'CV отправлены'",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS late_edit_at TIMESTAMPTZ",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS telegram_chat_id VARCHAR(40)",
    "ALTER TABLE clients ADD COLUMN IF NOT EXISTS invoice_template VARCHAR(4)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS service_type VARCHAR(30)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS equipment VARCHAR(300)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS cargo VARCHAR(120)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS tonnage NUMERIC(14, 3)",
    "UPDATE jobs j SET service_type = r.type FROM requests r WHERE r.job_id = j.id AND j.service_type IS NULL",
    "ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS extra_lines JSON",
    "ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS doc_url TEXT",
    "ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS pdf_url TEXT",
    "ALTER TABLE sales_invoices ADD COLUMN IF NOT EXISTS annex_url TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS digest BOOLEAN NOT NULL DEFAULT true",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS late_edit_by INTEGER REFERENCES users(id)",
    "ALTER TABLE jobs ADD COLUMN IF NOT EXISTS late_edit_months VARCHAR(100)",
]


def upgrade(engine: Engine):
    with engine.begin() as c:
        for s in STEPS:
            c.execute(text(s))
