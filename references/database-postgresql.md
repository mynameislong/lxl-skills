# PostgreSQL 建表与改表

项目强制规范、框架及数据契约优先，其余采用以下默认值。增改列按用途选读，新建业务表另核对末尾模板。

## 字段

- 命名默认小写加下划线。用 `COMMENT ON TABLE` 和 `COMMENT ON COLUMN` 写中文注释。金额和单价用 `numeric(p,s)`，按同类业务核定精度、数量小数位及比例单位。
- 时间点用 `timestamp with time zone`，C# 映射 `DateTimeOffset`，可空用 `DateTimeOffset?`。核对 UTC 写入与展示转换。纯日期可用 `date`，按项目映射 `DateOnly` 或兼容类型。
- 附件元数据、扩展属性等结构化 JSON 用 `jsonb`，禁用 `text` 或 `varchar` 存 JSON。区分对象、数组和空值，核对序列化。高频过滤或关联属性优先独立列，按查询需求评估 GIN 索引。

## 编码唯一性

对 `code` 等编码先查业务用途、必填性、大小写和唯一范围。允许重复的关联或历史编码按需建普通索引。要求仅有效记录唯一时，必须按实际删除条件建部分唯一索引。下例为表内唯一。

```sql
CREATE UNIQUE INDEX uk_mc_material_code_not_deleted
ON mc_material (code) WHERE is_deleted = false;
```

租户内唯一用 `(tenant_id, code)`，按版本区分时纳入版本列。唯一索引默认允许多个 NULL，必填列另设 `NOT NULL`。新增、修改、删除后复用及恢复校验须与数据库约束一致。缺少所需删除标记或已有冲突约束时，先确认迁移方案。

## 新建业务表

必须包含以下 10 列，重点核对 `creator_name` 和 `modifier_name`。主键映射 `Guid`，UUID 生成沿用项目方式，禁止 `serial` 和 `bigint` 自增主键。关联表、日志、快照或临时表有明确专项设计时按其设计处理。

```sql
id uuid NOT NULL PRIMARY KEY,
creator_id uuid,
creator_name varchar(100),
creation_time timestamp with time zone,
modifier_id uuid,
modifier_name varchar(100),
modification_time timestamp with time zone,
is_deleted boolean NOT NULL DEFAULT false,
deleter_id uuid,
delete_time timestamp with time zone
```
