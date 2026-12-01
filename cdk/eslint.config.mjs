// ESLint's and typescript-eslint's recommended rules. Layout is Prettier's
// (.prettierrc.json), so nothing here is about formatting.
import eslint from '@eslint/js';
import tseslint from 'typescript-eslint';

export default [
  { ignores: ['cdk.out/'] },
  eslint.configs.recommended,
  ...tseslint.configs.recommended,
];
