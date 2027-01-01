"""Start the worker with the settings in .env:  python -m platform_app.run_worker"""
import asyncio

from dotenv import load_dotenv

if __name__ == "__main__":
    load_dotenv(".env")  # before the import below, which reads DATABASE_URL
    from platform_app.server.worker import main

    asyncio.run(main())
