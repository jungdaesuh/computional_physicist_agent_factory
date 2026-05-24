// @ts-check
//
// Minimal ESLint flat config for the operator console. It layers ESLint's and
// typescript-eslint's recommended rules, the React Hooks rules, and — to enforce
// the project's hard coding rules — bans `any` casts and `@ts-` suppression
// comments. Type-aware linting is intentionally NOT enabled: `npx tsc --noEmit`
// (the `typecheck` script + CI gate) already provides full type checking, so
// this stays fast and dependency-light.

import js from '@eslint/js';
import tseslint from 'typescript-eslint';
import reactHooks from 'eslint-plugin-react-hooks';
import globals from 'globals';

export default tseslint.config(
  { ignores: ['dist', 'node_modules'] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ['src/**/*.{ts,tsx}'],
    plugins: { 'react-hooks': reactHooks },
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: globals.browser,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      // Hard project rules: no `any`, no type-suppression comments.
      '@typescript-eslint/no-explicit-any': 'error',
      '@typescript-eslint/ban-ts-comment': 'error',
    },
  },
);
