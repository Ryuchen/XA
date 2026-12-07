import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

/**
 * 三端共用规则。「冻结存量、拦住新增」的做法：
 *
 * 每条规则都没开成 error——存量代码还有 519 个问题没清完，直接开 error 会让
 * 所有人无法提交。真正的 CI 门槛在 fronted/baseline.json：脚本重新统计每条
 * 规则的命中数，超过基线就失败。这样任何人新增一处违规都会被拦下，而存量
 * 代码可以按模块慢慢还债。
 *
 * 别直接把规则改成 error，除非对应模块的错误已清零。
 */
export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      globals: globals.browser,
    },
    rules: {
      'react-refresh/only-export-components': 'off',
    },
  },
])