-- 61_factsheet_template_settings.sql
-- ---------------------------------------------------------------
-- factsheet_template.settings: what belongs to the sheet as a whole
-- and not to any one block - for now the page orientation
-- ({"orientation": "portrait" | "landscape"}).
--
-- A JSONB document and not a column per setting: sheet-level options
-- are few, optional and read together with the template, and the
-- next one (a logo, a footer line) should not need another ALTER.
-- An empty document means the defaults.
--
-- How each block is laid out (its width in the sheet's six-column
-- grid, a chart's height) lives with the block, inside `blocks`.
-- ---------------------------------------------------------------

ALTER TABLE factsheet_template
    ADD COLUMN IF NOT EXISTS settings JSONB NOT NULL DEFAULT '{}'::jsonb;
