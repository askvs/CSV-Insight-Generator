const test = require('node:test');
const assert = require('node:assert/strict');

const suggestions = require('../static/js/suggestions.js');

const sampleSalesColumns = {
  transaction_id: { dtype: 'object', n_unique: 10, null_count: 0, null_pct: 0 },
  customer_id: { dtype: 'object', n_unique: 10, null_count: 0, null_pct: 0 },
  customer_segment: {
    dtype: 'object',
    n_unique: 3,
    null_count: 0,
    null_pct: 0,
    categories: ['Enterprise', 'SMB', 'Consumer'],
    top_values_by_row_count: { Enterprise: 4, SMB: 3, Consumer: 3 },
  },
  product_category: {
    dtype: 'object',
    n_unique: 4,
    null_count: 0,
    null_pct: 0,
    categories: ['Cloud Computing', 'Hardware', 'Peripherals', 'Software'],
    top_values_by_row_count: { Hardware: 4, 'Cloud Computing': 3, Software: 2, Peripherals: 1 },
  },
  units: {
    dtype: 'int64',
    n_unique: 9,
    null_count: 0,
    null_pct: 0,
    stats: { mean: 5.6, std: 3.4, min: 1, '25%': 2, '50%': 5, '75%': 9, max: 12 },
  },
  unit_price: {
    dtype: 'float64',
    n_unique: 9,
    null_count: 0,
    null_pct: 0,
    stats: { mean: 78.4, std: 61.2, min: 19.99, '25%': 29.99, '50%': 45.5, '75%': 124.99, max: 199.99 },
  },
  total_spend: {
    dtype: 'float64',
    n_unique: 10,
    null_count: 0,
    null_pct: 0,
    stats: { mean: 402.1, std: 331.7, min: 39.98, '25%': 89.99, '50%': 349.97, '75%': 624.98, max: 999.95 },
  },
  payment_method: {
    dtype: 'object',
    n_unique: 4,
    null_count: 0,
    null_pct: 0,
    categories: ['Credit Card', 'Wire Transfer', 'PayPal', 'Check'],
  },
  region: {
    dtype: 'object',
    n_unique: 3,
    null_count: 0,
    null_pct: 0,
    categories: ['North America', 'Europe', 'Asia'],
  },
};

test('classifies ID columns separately from useful dimensions', () => {
  assert.equal(
    suggestions.classifyColumnRole('transaction_id', sampleSalesColumns.transaction_id, 10),
    'id'
  );
  assert.equal(
    suggestions.classifyColumnRole('customer_id', sampleSalesColumns.customer_id, 10),
    'id'
  );
  assert.equal(
    suggestions.classifyColumnRole('customer_segment', sampleSalesColumns.customer_segment, 10),
    'dimension'
  );
  assert.equal(
    suggestions.classifyColumnRole('total_spend', sampleSalesColumns.total_spend, 10),
    'measure'
  );
  assert.equal(
    suggestions.classifyColumnRole('order_date', { dtype: 'datetime64[ns]', n_unique: 8 }, 10),
    'date'
  );
  assert.equal(
    suggestions.classifyColumnRole('free_text_notes', { dtype: 'object', n_unique: 4200 }, 5000),
    'text'
  );
});

test('treats a near-unique numeric column on a large table as an ID', () => {
  assert.equal(
    suggestions.classifyColumnRole('row_number', { dtype: 'int64', n_unique: 5000 }, 5000),
    'id'
  );
});

test('builds dataset-specific questions from the real columns', () => {
  const questions = suggestions.buildLocalSuggestions(sampleSalesColumns, {
    tableName: 'sample_sales_data',
    rowCount: 10,
  });

  assert.ok(questions.length >= 6, 'expected a useful number of suggestions');
  assert.match(questions[0].prompt, /customer_segment/);
  assert.match(questions[0].prompt, /total_spend/);

  const allText = questions.map(q => `${q.label} ${q.prompt}`).join('\n');
  assert.ok(allText.includes('total_spend'));
  assert.ok(!/Top transaction_id by/i.test(allText), 'ID columns must not drive suggestions');

  const labels = questions.map(q => q.label);
  assert.equal(new Set(labels).size, labels.length, 'labels should be unique');
  const prompts = questions.map(q => q.prompt);
  assert.equal(new Set(prompts).size, prompts.length, 'prompts should be unique');
});

test('prefers business dimensions over payment/administrative ones', () => {
  // The server serializes profiles with alphabetically sorted keys, so
  // payment_method arrives before product_category. Priority must not depend on that.
  const columns = {};
  Object.keys(sampleSalesColumns).sort().forEach(name => {
    columns[name] = sampleSalesColumns[name];
  });
  const questions = suggestions.buildLocalSuggestions(columns, {
    tableName: 'sample_sales_data',
    rowCount: 10,
  });
  const crossQuestion = questions.find(q => /combination/.test(q.prompt));
  assert.ok(crossQuestion, 'expected a cross-dimension question');
  assert.match(crossQuestion.prompt, /product_category/);
  assert.doesNotMatch(crossQuestion.prompt, /payment_method/);
});

test('adds a time-trend question when a date column exists', () => {
  const columns = {
    ...sampleSalesColumns,
    order_date: {
      dtype: 'datetime64[ns]',
      n_unique: 8,
      null_count: 0,
      null_pct: 0,
      stats: { min: '2024-01-05 00:00:00', max: '2024-09-21 00:00:00' },
    },
  };
  const questions = suggestions.buildLocalSuggestions(columns, {
    tableName: 'sample_sales_data',
    rowCount: 10,
  });
  const text = questions.map(q => q.prompt).join(' ');
  assert.match(text, /order_date/);
  assert.match(text, /2024-01-05/);
  assert.match(text, /2024-09-21/);
});

test('asks a targeted missing-values question when columns have nulls', () => {
  const columns = {
    ...sampleSalesColumns,
    region: { ...sampleSalesColumns.region, null_count: 2, null_pct: 20 },
  };
  const questions = suggestions.buildLocalSuggestions(columns, {
    tableName: 'sample_sales_data',
    rowCount: 10,
  });
  const text = questions.map(q => q.prompt).join(' ').toLowerCase();
  assert.match(text, /missing/);
  assert.match(text, /region/);
  assert.match(text, /20/);
});

test('falls back gracefully when only identifier columns are present', () => {
  const columns = {
    row_id: { dtype: 'object', n_unique: 100, null_count: 0, null_pct: 0 },
  };
  const questions = suggestions.buildLocalSuggestions(columns, { tableName: 'ids_only', rowCount: 100 });
  assert.ok(questions.length >= 2);
  questions.forEach(q => {
    assert.ok(q.icon && q.label && q.prompt);
  });
});

test('dataset signatures differ between tables and are stable within one', () => {
  const a = suggestions.buildDatasetSignature(sampleSalesColumns, { tableName: 'sales', rowCount: 10 });
  const a2 = suggestions.buildDatasetSignature(sampleSalesColumns, { tableName: 'sales', rowCount: 10 });
  const b = suggestions.buildDatasetSignature(sampleSalesColumns, { tableName: 'marketing', rowCount: 10 });
  assert.equal(a, a2);
  assert.notEqual(a, b);
});
