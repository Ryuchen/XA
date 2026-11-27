# SPEC-E9 初次招聘报名

本切片对应 SA12、M5–M6、开发 09 E09 和验收14。申请人通过本店域名选择开放岗位，提交资料后凭原用户名和密码查询自己的报名进度。[SA12 批复](../../prd/39-SaaS缺口整改审批单.md#sa12-运营增长功能子集)

- `GET /api/provider-registration/rules/` 新增 `recruitment_positions`，含本店当前开放岗位的 `code`、`title`、`version`。
- 沿 `POST /api/provider-registration/` 的原资料和文件契约提交 `position_code`、`expected_position_version`、`client_request_id`。本店事务锁定对应岗位，核对当前开放规则和版本，保存申请、原回执和规则关联。同店同申请账号、同号、同密码及同内容恢复原 201；改资料或文件字节后同号返回 409。停招、规则版本变化或内容合规服务暂不可用时仍可恢复原回执。新申请按当前规则校验，拒绝时不建申请。
- 本人密码进度 `POST /api/provider-registration/status/` 增加 `recruitment.position_code` 和 `recruitment.version`，补交仍沿用原岗位并递增资料版本。申请人响应不含实名资料及文件引用。后台申请审核详情可见岗位；原注册审批拒绝对该申请直接开户及记押金。成绩和录取需匹配申请资料版本，后台直接开户、存量或退役重入及接单入口另行接入。
- 实现复用 `ProviderRegistration` 和本店原私有上传流程；`users/0058` 追加可空岗位规则、请求号、内容摘要及回执。本店同号竞争可用原请求重试。回退保留已有申请和回执，已有岗位申请仍走录取门禁。
- 隔离验证覆盖双域名同用户名、同岗位及异版本、停招、错密码、改内容、原回执、原审核拒绝和旧注册。申请页及后台录取页面接线交前端团队，M7 最终联调待办。
