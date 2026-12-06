// Dataset-aware suggestion engine (no DOM, no dependencies).
// Exposed as window.CSVInsightsSuggestions in the browser and via module.exports in Node.
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.CSVInsightsSuggestions = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  const MEASURE_HINTS = [
    'revenue', 'spend', 'sales', 'amount', 'price', 'profit', 'cost', 'margin',
    'value', 'total', 'units', 'quantity', 'qty', 'count', 'score', 'rating',
    'age', 'duration', 'salary', 'income', 'discount', 'tax', 'fee', 'balance',
    'visits', 'clicks', 'views', 'orders', 'volume', 'weight', 'distance', 'rate',
    'percent', 'pct', 'commission', 'refund'
  ];

  // Business priority of dimension names (higher = more interesting to a user)
  const DIMENSION_WEIGHTS = {
    segment: 3, category: 3, product: 3, customer: 3,
    region: 2.5, country: 2.5, market: 2.5,
    state: 2, city: 2, industry: 2, department: 2, employee: 2, plan: 2,
    tier: 2, brand: 2, campaign: 2,
    type: 1.5, status: 1.5, channel: 1.5, group: 1.5, class: 1.5,
    store: 1.5, role: 1.5, level: 1.5, supplier: 1.5,
    payment: 1, method: 1, source: 1, medium: 1, gender: 1
  };

  const DATE_HINTS = [
    'date', 'time', 'timestamp', 'year', 'month', 'day', 'week', 'quarter',
    'created', 'updated', 'period', 'datetime', 'epoch'
  ];

  const ID_HINTS = [
    'id', 'uuid', 'guid', 'key', 'code', 'number', 'num', 'index', 'rowid'
  ];

  function normaliseName(name) {
    return String(name == null ? '' : name)
      .replace(/([a-z0-9])([A-Z])/g, '$1_$2')
      .toLowerCase()
      .trim();
  }

  function tokens(name) {
    return normaliseName(name).split(/[^a-z0-9]+/).filter(Boolean);
  }

  function hintScore(name, hints) {
    const norm = normaliseName(name);
    const parts = tokens(name);
    let score = 0;
    hints.forEach(hint => {
      if (parts.includes(hint)) score += 2;
      else if (norm.includes(hint)) score += 1;
    });
    return score;
  }

  function dimensionHintScore(name) {
    const parts = tokens(name);
    const norm = normaliseName(name);
    let score = 0;
    let matched = false;
    parts.forEach(part => {
      if (DIMENSION_WEIGHTS[part]) {
        score += DIMENSION_WEIGHTS[part];
        matched = true;
      }
    });
    if (!matched) {
      Object.keys(DIMENSION_WEIGHTS).forEach(hint => {
        if (norm.includes(hint)) score += DIMENSION_WEIGHTS[hint] * 0.5;
      });
    }
    return score;
  }

  function isNumericDtype(dtype) {
    const dt = String(dtype || '').toLowerCase();
    return dt.includes('int') || dt.includes('float') || dt.includes('decimal')
      || dt.includes('double') || dt.includes('number');
  }

  function isDateDtype(dtype) {
    const dt = String(dtype || '').toLowerCase();
    return dt.includes('datetime') || dt.includes('date') || dt.includes('time');
  }

  function looksLikeIdName(name) {
    const parts = tokens(name);
    if (!parts.length) return false;
    const last = parts[parts.length - 1];
    if (ID_HINTS.includes(last)) return true;
    const joined = parts.join('');
    if (joined === 'id' || joined === 'uuid' || joined === 'guid') return true;
    return ID_HINTS.some(hint => hint.length > 2 && joined.endsWith(hint));
  }

  function columnNullPct(info) {
    const n = Number(info && info.null_pct);
    return Number.isFinite(n) ? n : 0;
  }

  function classifyColumnRole(name, info, rowCount) {
    const details = info || {};
    const rows = Number(rowCount) || 0;
    const nUnique = Number(details.n_unique);

    if (hintScore(name, DATE_HINTS) > 0 || isDateDtype(details.dtype)) return 'date';

    if (looksLikeIdName(name)) return 'id';
    if (isNumericDtype(details.dtype) && Number.isFinite(nUnique) && rows >= 30 && nUnique >= rows * 0.98) {
      return 'id';
    }

    if (isNumericDtype(details.dtype) || hintScore(name, MEASURE_HINTS) > 0) return 'measure';

    if (Number.isFinite(nUnique) && nUnique <= 1) return 'constant';

    if (Number.isFinite(nUnique) && nUnique <= 60) return 'dimension';

    const avgLen = Number(details.avg_str_len);
    if (Number.isFinite(avgLen) && avgLen <= 40 && !Number.isFinite(nUnique)) return 'dimension';

    return 'text';
  }

  function topValues(info, limit) {
    const details = info || {};
    const max = limit || 3;
    const values = [];
    if (Array.isArray(details.categories)) {
      details.categories.forEach(v => values.push(String(v)));
    }
    if (details.top_values_by_row_count && typeof details.top_values_by_row_count === 'object') {
      Object.keys(details.top_values_by_row_count).forEach(v => values.push(String(v)));
    }
    const unique = [];
    values.forEach(v => {
      const clean = v.trim();
      if (clean && !unique.includes(clean)) unique.push(clean);
    });
    return unique.slice(0, max);
  }

  function formatList(values) {
    if (!values.length) return '';
    if (values.length === 1) return values[0];
    if (values.length === 2) return `${values[0]} and ${values[1]}`;
    return `${values.slice(0, -1).join(', ')}, and ${values[values.length - 1]}`;
  }

  function formatDate(value) {
    const text = String(value == null ? '' : value).trim();
    return text ? text.slice(0, 10) : '';
  }

  function formatNumber(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return null;
    if (Math.abs(n) >= 1000) return n.toLocaleString('en-US', { maximumFractionDigits: 0 });
    if (Math.abs(n) >= 10) return n.toLocaleString('en-US', { maximumFractionDigits: 1 });
    return n.toLocaleString('en-US', { maximumFractionDigits: 2 });
  }

  function buildLocalSuggestions(columns, meta) {
    const cols = columns || {};
    const info = meta || {};
    const rowCount = Number(info.rowCount) || 0;
    const names = Object.keys(cols);

    const groups = { id: [], measure: [], dimension: [], date: [], text: [], constant: [] };
    names.forEach(name => {
      const role = classifyColumnRole(name, cols[name], rowCount);
      (groups[role] || groups.text).push(name);
    });

    const measureScore = name => hintScore(name, MEASURE_HINTS) * 2
      + (cols[name] && cols[name].stats ? 1 : 0)
      - columnNullPct(cols[name]) / 100;
    const dimensionScore = name => {
      const nUnique = Number(cols[name] && cols[name].n_unique);
      let fit = 0;
      if (Number.isFinite(nUnique)) {
        if (nUnique >= 2 && nUnique <= 20) fit = 3;
        else if (nUnique <= 60) fit = 1.5;
      }
      return dimensionHintScore(name) * 2 + fit - columnNullPct(cols[name]) / 50;
    };

    const measures = groups.measure.slice().sort((a, b) => measureScore(b) - measureScore(a));
    const dimensions = groups.dimension.slice().sort((a, b) => dimensionScore(b) - dimensionScore(a));
    const dateColumn = groups.date[0];

    const measure = measures[0];
    const measure2 = measures[1];
    const dim = dimensions[0];
    const dim2 = dimensions[1];
    const idColumn = groups.id[0];

    const questions = [];
    const seen = new Set();
    const push = (icon, label, prompt) => {
      if (!prompt || seen.has(prompt)) return;
      seen.add(prompt);
      questions.push({ icon, label, prompt });
    };

    const dimValues = dim ? topValues(cols[dim], 3) : [];
    const dimExample = dimValues.length ? ` Top values include ${formatList(dimValues)}.` : '';

    if (dim && measure) {
      push(
        '📊',
        `Top ${dim} by ${measure}`,
        `Which ${dim} generates the most ${measure}? Rank the groups and chart their share of total ${measure}.${dimExample}`
      );
    }

    if (dim && dim2 && measure) {
      const dim2Values = topValues(cols[dim2], 2);
      const comboExample = dim2Values.length ? ` Compare combinations such as ${formatList(dim2Values)}.` : '';
      push(
        '🧩',
        `${dim} × ${dim2} performance`,
        `Which ${dim} and ${dim2} combination performs best on ${measure}? Show the top 10 combinations and call out the weakest one.${comboExample}`
      );
    }

    if (dim && measure) {
      push(
        '⚖️',
        `Avg ${measure} by ${dim}`,
        `How does average ${measure} differ across ${dim}? Rank them and explain the gap between the best and worst group.`
      );
    }

    if (dateColumn && measure) {
      const stats = (cols[dateColumn] && cols[dateColumn].stats) || {};
      const from = formatDate(stats.min);
      const to = formatDate(stats.max);
      const range = from && to ? ` from ${from} to ${to}` : '';
      push(
        '📈',
        `${measure} over time`,
        `How has ${measure} changed${range ? ` over ${dateColumn}${range}` : ` over ${dateColumn}`}? Show the trend and highlight the biggest period-over-period swing.`
      );
    }

    if (measure && measure2) {
      push(
        '🔗',
        `${measure} vs ${measure2}`,
        `Is there a real relationship between ${measure} and ${measure2}, or is it driven by a few extreme records? Quantify the correlation and check the effect of outliers.`
      );
    }

    if (measure) {
      const stats = (cols[measure] && cols[measure].stats) || {};
      const low = stats['25%'];
      const high = stats['75%'];
      const lowText = formatNumber(low);
      const highText = formatNumber(high);
      const band = lowText && highText ? ` outside the ${lowText}–${highText} interquartile range` : '';
      push(
        '🔍',
        `${measure} outliers`,
        `Which records have unusually high or low ${measure}${band}? Show the largest outliers and how much of the total ${measure} they represent.`
      );
    }

    if (dim) {
      push(
        '🔢',
        `${dim} volume share`,
        `Which ${dim} accounts for the most records, and does its average ${measure || 'activity'} match its volume? Flag any group that is over- or under-represented.`
      );
    }

    if (measure) {
      push(
        '🎯',
        `${measure} concentration`,
        `What share of total ${measure} comes from the top 10% of ${idColumn || 'records'}? Tell me whether performance depends on a small set of high-value rows.`
      );
    }

    const missing = names
      .map(name => ({ name, pct: columnNullPct(cols[name]), count: Number(cols[name] && cols[name].null_count) || 0 }))
      .filter(item => item.pct > 0)
      .sort((a, b) => b.pct - a.pct);
    if (missing.length) {
      const worst = missing[0];
      push(
        '🧹',
        `Missing ${worst.name}`,
        `${worst.name} is missing in ${worst.pct}% of rows (${worst.count} records). Do incomplete rows differ from complete ones, and should I drop, impute, or investigate them?`
      );
    }

    if (idColumn) {
      push(
        '🧹',
        `Duplicate ${idColumn} check`,
        `Are there duplicate ${idColumn} values or fully repeated rows? List the duplicates and explain what should be fixed.`
      );
    }

    if (questions.length < 2) {
      push(
        '📊',
        'Profile this dataset',
        'Summarize what this dataset contains, which columns look most important, and what the most useful first analysis would be.'
      );
      push(
        '🧹',
        'Data quality check',
        'Check for missing values, duplicates, and data quality issues in this dataset, then summarize what I should fix.'
      );
    }

    return questions;
  }

  function buildDatasetSignature(columns, meta) {
    const cols = columns || {};
    const info = meta || {};
    const names = Object.keys(cols).sort().join(',');
    return [
      String(info.tableName || ''),
      String(Number(info.rowCount) || 0),
      String(names.length),
      names
    ].join('|');
  }

  return {
    classifyColumnRole,
    buildLocalSuggestions,
    buildDatasetSignature
  };
});
