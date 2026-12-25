# Upstream Delta Auditor

审计当前 Git 功能分支与 upstream 默认分支之间的新增提交，逐个分析 diff，并生成同步决策报告。

## 安装

将整个目录放入项目：

```text
skills/upstream-delta-auditor/
```

目录结构：

```text
upstream-delta-auditor/
├── SKILL.md
├── README.md
└── references/
    └── report-template.md
```

## 使用

在功能分支上向 Agent 发送：

```text
使用 upstream-delta-auditor 审计当前分支。
```

Skill 会执行：

1. Fetch upstream。
2. 使用 gup 算法计算 merge-base。
3. 列出 merge-base 到 upstream HEAD 之间的全部 commits。
4. 逐个审查完整 diff。
5. 判断每个 commit 是否需要同步，以及具体如何同步。
6. 输出完整的逐 commit 审计表和整体同步方案。

## 安全约定

默认只进行审计，不执行 merge、rebase、cherry-pick 或 push，不修改工作区。
