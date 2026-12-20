# Quant & Low-Latency Infra Preset

This directory provides an example domain preset containing a 42-group bilingual (`EN <-> ZH`) quantitative trading, market microstructure, and low-latency systems infrastructure synonym glossary.

## Usage

Copy or point `paths.glossary_path` in your gitignored `config/config.yaml` to this preset:

```yaml
paths:
  glossary_path: presets/quant_infra/synonym_glossary.yaml
```

You can also add optional `off_topic_demote_terms` and `core_domain_terms` lists directly inside your local glossary YAML if you want deterministic off-topic demotion during `--no-llm` filtering.
