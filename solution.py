[__claude_meta:65b81f3b-c9e2-45f5-989b-8e549832871e__]: #


# 任务迁移排序Bug修复

## 问题分析

经过分析，这个bug有**三个叠加原因**：

1. **并发写入无锁保护**：多个任务并行迁移时，读取 `max(position)` 存在竞态条件，多个任务拿到相同的 position 值
2. **缺少事务保护**：迁移过程不是原子操作，中间状态可见
3. **position 字段未正确维护**：迁移时只改了 `project_id`，没有重新计算目标项目中的 `position`（排序字段），导致依赖 `created_at` 排序实际上是个 fallback，真正的列表渲染依赖的是 `position`

下面是完整修复：

---

// app/models/task.py
```python
"""
Task model definition.
任务卡片模型，包含 position 字段用于项目内排序。
"""

from django.db import models
from django.utils import timezone


class Project(models.Model):
    """项目模型"""
    name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "projects"

    def __str__(self):
        return self.name


class Task(models.Model):
    """
    任务卡片模型。

    注意: position 字段用于项目内的排序显示。
    前端列表渲染时应使用 order_by('position', 'created_at')，
    而非仅依赖 created_at。
    """

    class Status(models.TextChoices):
        TODO = "todo", "待办"
        IN_PROGRESS = "in_progress", "进行中"
        DONE = "done", "已完成"

    title = models.CharField(max_length=500, verbose_name="任务标题")
    description = models.TextField(blank=True, default="", verbose_name="任务描述")
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="tasks",
        verbose_name="所属项目",
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.TODO,
        verbose_name="状态",
    )
    # ★ 关键字段：项目内排序位置，数值越小越靠前
    position = models.IntegerField(
        default=0,
        db_index=True,
        verbose_name="排序位置",
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="创建时间")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="更新时间")
    migrated_at = models.DateTimeField(
        null=True, blank=True, verbose_name="迁移时间"
    )
    # 记录迁移来源，方便追溯
    migrated_from_project = models.ForeignKey(
        Project,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="migrated_tasks",
        verbose_name="迁移来源项目",
    )

    class Meta:
        db_table = "tasks"
        # ★ 默认排序：先按 position 升序，再按 created_at 升序
        ordering = ["position", "created_at"]
        indexes = [
            models.Index(
                fields=["project", "position"],
                name="idx_task_project_position",
            ),
        ]

    def __str__(self):
        return f"[{self.project_id}] #{self.id} {self.title}"
```

// app/services/task_migrate_original_buggy.py
```python
"""
★★★ 这是原始的有 BUG 的版本，仅用于对比参考 ★★★

Bug 分析:
1. 使用了 ThreadPoolExecutor 并行迁移，导致多个线程同时读写 position，竞态条件
2. 没有数据库事务保护，迁移过程中崩溃会导致部分迁移、数据不一致
3. _get_next_position() 在并发下会返回相同的值给多个任务
4. 只改了 project_id，position 字段的赋值存在竞态
"""

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List

from app.models.task import Task

logger = logging.getLogger(__name__)


class TaskMigrateService:
    """原始有bug的迁移服务"""

    def _get_next_position(self, project_id: int) -> int:
        """获取目标项目中下一个可用的 position"""
        # ★ BUG: 并发调用时，多个线程会拿到相同的 max_position
        max_pos = (
            Task.objects.filter(project_id=project_id)
            .order_by("-position")
            .values_list("position", flat=True)
            .first()
        )
        return (max_pos or 0) + 1

    def _migrate_single_task(self, task_id: int, new_project_id: int) -> dict:
        """迁移单个任务"""
        try:
            task = Task.objects.get(id=task_id)
            # ★ BUG: 没有事务保护，没有锁
            task.project_id = new_project_id
            task.position = self._get_next_position(new_project_id)
            task.save()
            return {"task_id": task_id, "success": True}
        except Exception as e:
            return {"task_id": task_id, "success": False, "error": str(e)}

    def bulk_migrate(
        self, task_ids: List[int], new_project_id: int
    ) -> dict:
        """
        批量迁移任务到目标项目。
        ★ BUG: 使用线程池并行处理，导致 position 竞态条件
        """
        results = []

        # ★ BUG 根源：并行迁移导致 position 冲突
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(
                    self._migrate_single_task, tid, new_project_id
                ): tid
                for tid in task_ids
            }
            for future in as_completed(futures):
                results.append(future.result())

        # 这行查询本身没问题，但此时数据库里的 position 已经乱了
        migrated = Task.objects.filter(
            project_id=new_project_id
        ).order_by("created_at")

        return {
            "migrated_count": sum(1 for r in results if r["success"]),
            "results": results,
            "task_order": list(migrated.values_list("id", flat=True)),
        }
```

// app/services/task_migrate.py
```python
"""
任务批量迁移服务 (已修复版本)

修复内容:
  1. 移除并行处理，改为在单个数据库事务内串行迁移
  2. 使用 select_for_update() 对目标项目的任务加行锁，防止并发写入冲突
  3. 正确计算并连续分配 position 值
  4. 迁移前按 created_at 排序源任务，保证迁移后顺序与创建时间一致
  5. 添加完整的错误处理和回滚机制

核心原则:
  - 迁移是一个原子操作，要么全部成功，要么全部回滚
  - position 必须在锁保护下分配，杜绝竞态条件
"""

import logging
from dataclasses import dataclass, field
from typing import List, Optional

from django.db import transaction, IntegrityError, DatabaseError
from django.db.models import Max, F
from django.utils import timezone

from app.models.task import Task, Project

logger = logging.getLogger(__name__)

# position 步长，留出间隔方便后续插入（无需每次重排）
POSITION_GAP = 100


# ──────────────────────────────────────────────
# 数据类：迁移请求 & 结果
# ──────────────────────────────────────────────

@dataclass
class MigrateRequest:
    """迁移请求参数"""
    task_ids: List[int]
    target_project_id: int
    # 是否保留原始 created_at 排序（True=按创建时间，False=按选择顺序）
    preserve_creation_order: bool = True
    # 操作人 ID（用于审计日志）
    operator_id: Optional[int] = None


@dataclass
class MigrateResult:
    """单个任务迁移结果"""
    task_id: int
    success: bool
    new_position: int = 0
    error: Optional[str] = None


@dataclass
class BulkMigrateResult:
    """批量迁移总结果"""
    success: bool = True
    migrated_count: int = 0
    total_requested: int = 0
    results: List[MigrateResult] = field(default_factory=list)
    task_order: List[int] = field(default_factory=list)
    error: Optional[str] = None


# ──────────────────────────────────────────────
# 异常定义
# ──────────────────────────────────────────────

class MigrationError(Exception):
    """迁移过程中的业务异常"""
    pass


class ProjectNotFoundError(MigrationError):
    pass


class TaskNotFoundError(MigrationError):
    pass


class SameProjectError(MigrationError):
    pass


# ──────────────────────────────────────────────
# 核心服务
# ──────────────────────────────────────────────

class TaskMigrateService:
    """
    任务批量迁移服务。

    使用方式:
        service = TaskMigrateService()
        result = service.bulk_migrate(MigrateRequest(
            task_ids=[1, 2, 3],
            target_project_id=42,
        ))
    """

    def bulk_migrate(self, request: MigrateRequest) -> BulkMigrateResult:
        """
        将多个任务批量迁移到目标项目。

        整个迁移在一个数据库事务中完成：
          1. 校验目标项目存在
          2. 校验并加载源任务（按 created_at 排序）
          3. 获取目标项目当前最大 position（加锁）
          4. 串行迁移每个任务，分配连续递增的 position
          5. 更新源项目中剩余任务的 position（可选，消除空洞）

        Args:
            request: 迁移请求参数

        Returns:
            BulkMigrateResult: 迁移结果

        Raises:
            MigrationError: 业务校验失败时抛出
        """
        result = BulkMigrateResult(total_requested=len(request.task_ids))

        # ── 前置校验（事务外，快速失败） ──
        if not request.task_ids:
            result.error = "任务ID列表不能为空"
            result.success = False
            return result

        try:
            self._validate_target_project(request.target_project_id)
        except MigrationError as e:
            result.success = False
            result.error = str(e)
            return result

        # ── 在数据库事务内执行迁移 ──