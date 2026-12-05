-- 60_factsheet_template.sql
-- ---------------------------------------------------------------
-- factsheet_template: a factsheet a team has composed from the
-- catalog of blocks (tables, charts, figures and text taken from the
-- platform's own screens).
--
-- A template stores WHAT the sheet shows and in which order, never
-- the figures: `blocks` is the ordered list of {key, title, params},
-- where `key` names a block of the catalog (web/api/services/
-- factsheets.py) and `params` what that block was asked for (a
-- benchmark, a period, a window). The figures are computed when the
-- sheet is rendered, at the control date chosen then, so a template
-- made in March prints April's numbers in April.
--
-- The list lives in one JSONB document because it is read and
-- written whole - the editor saves the sheet, not a block - and its
-- order is the sheet's order. The catalog is code, not a table: a
-- block is a function, and a key the code no longer knows renders as
-- a block that says so instead of breaking the sheet.
--
-- `fund` is the fund type the sheet is about; NULL lets the reader
-- choose it when the sheet is rendered.
-- ---------------------------------------------------------------

CREATE TABLE IF NOT EXISTS factsheet_template (
    template_id   INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name          TEXT        NOT NULL,
    team          TEXT        NOT NULL DEFAULT '',
    description   TEXT        NOT NULL DEFAULT '',
    fund          SMALLINT,
    blocks        JSONB       NOT NULL DEFAULT '[]'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (team, name)
);
