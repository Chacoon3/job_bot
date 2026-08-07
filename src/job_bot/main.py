import uvicorn


def main() -> None:
    uvicorn.run(
        "job_bot.app_def:app",
        host="127.0.0.1",
        port=8080,
        reload=False,
        log_config=None,
        loop="auto",
    )


if __name__ == "__main__":
    main()
