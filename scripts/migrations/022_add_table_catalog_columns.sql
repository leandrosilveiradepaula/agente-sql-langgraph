-- Campo aditivo e opcional no catalogo versionado de tabelas.
--
-- `columns` guarda as colunas fisicas aprovadas de cada tabela como
-- [{"name": ..., "data_type": ...}]. NULL significa "nao declarado" e o leitor
-- normaliza para lista vazia, entao versoes existentes mantem o fingerprint.
-- Nao altera dados nem outras colunas. Codigo anterior ignora o campo.

BEGIN;
SET LOCAL search_path TO :"context_schema";

ALTER TABLE ai_ducklake_table_catalog
  ADD COLUMN IF NOT EXISTS columns jsonb;

COMMENT ON COLUMN ai_ducklake_table_catalog.columns IS
  'Colunas fisicas versionadas: [{"name","data_type"}]. NULL = nao declarado.';

COMMIT;
