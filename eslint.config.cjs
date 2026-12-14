const js = require('@eslint/js');
const globals = require('globals');
const { importX } = require('eslint-plugin-import-x');
const prettier = require('eslint-config-prettier');

module.exports = [
  js.configs.recommended,
  importX.flatConfigs.recommended,
  prettier,
  {
    languageOptions: {
      globals: {
        ...globals.browser,
        $: 'readonly',
        Highcharts: 'readonly',
        MapboxGeocoder: 'readonly',
        d3: 'readonly',
        mapboxgl: 'readonly',
      },
    },
    rules: {
      semi: ['error', 'always'],
      'no-unused-vars': [
        'warn',
        { argsIgnorePattern: '^_', varsIgnorePattern: '^_', ignoreRestSiblings: true },
      ],
    },
  },
  {
    files: ['freesound/static/bw-frontend/src/pages/**/*.js'],
    languageOptions: { globals: globals.jquery },
    rules: {
      'block-scoped-var': 'off',
      'no-redeclare': 'off',
      'no-undef': 'off',
    },
  },
];
