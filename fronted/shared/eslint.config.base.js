import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'

/**
 * 三端共用规则。「冻结存量、拦住新增」的做法：
 *
 * 每条规则都没开成 error——存量代码还有 388 个问题没清完，直接开 error 会让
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
      // 开「带类型信息」的规则要能被 tsc 解析；三端各自用本端的 tsconfig.app.json。
      parserOptions: { projectService: './tsconfig.app.json' },
    },
    rules: {
      'react-refresh/only-export-components': 'off',
      // 以下两条在接入时存量就是 0 条，直接开成能看到的级别，新增即拦。
      // switch 分支没写全：新增枚举/联合类型成员时，漏处理的 switch 会被抓出来。
      '@typescript-eslint/switch-exhaustiveness-check': 'error',
      // await 了一个不用等的东西：`.then()` 写错、`await` 加在同步函数上都会被拦。
      '@typescript-eslint/await-thenable': 'error',
      // 没处理的 Promise：非 async 上下文里调异步函数忘了 catch，是「静默失败」的主要来源。
      // 存量 294 条（admin 237 / boss 23 / provider 34），由 eslint-baseline.json 冻结，只减不增。
      '@typescript-eslint/no-floating-promises': 'warn',
    },
  },
])