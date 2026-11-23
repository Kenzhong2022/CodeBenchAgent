from fastapi import FastAPI
from dotenv import load_dotenv

from routers import auth, crud, executor, media, problems, submissions, users

load_dotenv()
app = FastAPI(title="CodeBenchAgent", version="0.1.0")

# 路由注册顺序说明：problems 内部 /count 定义在 /{problem_id} 之前，
# 其余 router 前缀互不冲突，注册顺序不影响匹配
app.include_router(problems.router)
app.include_router(submissions.router)
app.include_router(crud.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(media.router)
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
