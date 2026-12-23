from contextlib import asynccontextmanager

from fastapi import FastAPI
from dotenv import load_dotenv

from jobs.scheduler import start_scheduler
from routers import auth, crud, executor, media, problems, reports, schedules, submissions, summaries, users, xhs_posts
from routers.feishu import router as feishu_router

load_dotenv()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """@describe: 应用启动时拉起定时总结任务调度器（每分钟扫描到期任务）。"""
    start_scheduler()
    yield


app = FastAPI(title="CodeBenchAgent", version="0.1.0", lifespan=lifespan)

# 路由注册顺序说明：problems 内部 /count 定义在 /{problem_id} 之前，
# 其余 router 前缀互不冲突，注册顺序不影响匹配
app.include_router(problems.router)
app.include_router(submissions.router)
app.include_router(crud.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(media.router)
app.include_router(xhs_posts.router)
app.include_router(reports.router)
app.include_router(summaries.router)
app.include_router(schedules.router)
app.include_router(feishu_router)
app.include_router(executor.router)


# ========== 基础接口 ==========
# ping测试接口
@app.get("/ping")
def ping():
    return {"msg": "pong", "status": "ok"}


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service_name": "CodeBenchAgent",
    }


if __name__ == "__main__":
    import os

    import uvicorn

    # 端口可用 PORT 环境变量覆盖（默认 8000，与 Next 端 CODEBENCH_API_URL 保持一致）
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=True)
