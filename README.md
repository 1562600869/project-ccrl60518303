# project-ccrl60518303
哥们，我们后端服务有个bug，在 `app/services/task_migrate.py` 里有个“批量迁移”功能。用户勾选多个任务卡片，点击“迁移到其他项目”按钮后，会调用这个服务。具体问题是：
