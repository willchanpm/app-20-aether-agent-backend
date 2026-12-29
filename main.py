import asyncio
import json
import logging
import os
import re
from typing import List

from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from pydantic import BaseModel

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=[
    "https://30-in-30-app-20.vercel.app", "http://localhost:3000"
], allow_methods=["GET"], allow_headers=["*"])


def model():
    return ChatOpenAI(model=os.getenv("OPENAI_MODEL", "gpt-5.4-mini"),
                      temperature=None, timeout=90, max_retries=1)


@tool
async def search_attractions(city: str, theme: str, num_days: int) -> str:
    """Find real attractions and activities matching travel interests."""
    reply = await model().ainvoke(
        f"Suggest real attractions, food and activities in {city} for {num_days} days "
        f"focused on {theme}. Give three brief options per day, grouped by area.")
    return reply.content


@tool
async def check_budget(amount: float, currency: str, num_days: int, city: str) -> str:
    """Estimate whether the total trip budget covers local costs."""
    reply = await model().ainvoke(
        f"Assess {amount} {currency} for {num_days} days in {city}. Estimate lodging, "
        "food, activities and local transport. Give a brief daily spending plan.")
    return reply.content


class Day(BaseModel):
    day: int
    activities: List[str]


class Plan(BaseModel):
    days: List[Day]


def event(kind, **fields):
    return "data: " + json.dumps(dict(type=kind, **fields)) + "\n\n"


async def run_tool(client, function, brief):
    request = client.bind_tools([function], tool_choice=function.name)
    response = await request.ainvoke(brief)
    call, = response.tool_calls
    if call["name"] != function.name:
        raise ValueError("Unexpected function")
    return await function.ainvoke(call["args"])


@app.get("/stream-plan")
async def stream_plan(destination: str, dates: str, currency: str, budget: float,
                      interests: List[str] = Query(default=[])):
    duration = re.search(r"(\d+)\s*(day|week)", dates, re.I)
    if not duration:
        raise HTTPException(422, "Specify a duration in days or weeks")
    count = int(duration[1]) * (7 if duration[2].lower() == "week" else 1)
    if not 1 <= count <= 31:
        raise HTTPException(422, "Choose 1 to 31 days")
    brief = (f"Destination: {destination}. Dates: {dates}. Duration: {count} days. "
             f"Total budget: {budget} {currency}. Interests: {', '.join(interests) or 'general'}.")

    async def stream():
        try:
            yield event("thought", content=f"Finding attractions and checking your budget in {destination}…")
            client = model()
            attractions, assessment = await asyncio.gather(
                run_tool(client, search_attractions, brief),
                run_tool(client, check_budget, brief))
            yield event("thought", content=assessment)
            yield event("thought", content=f"Organising your {count} days by neighbourhood…")
            planner = client.with_structured_output(Plan, method="json_schema", strict=True)
            plan = await planner.ainvoke(
                f"{brief} Plan exactly {count} days numbered from 1. Include at least two "
                "specific activities per day, meals, transport and estimated costs. "
                f"Use these suggestions: {attractions}. Respect this budget analysis: {assessment}")
            if ([d.day for d in plan.days] != list(range(1, count + 1))
                    or any(len(d.activities) < 2 for d in plan.days)):
                raise ValueError("Incomplete itinerary")
            yield event("final", payload={"title": f"Trip to {destination}", **plan.model_dump()})
            yield event("done")
        except Exception as exc:
            logging.error("Planner failed (%s, HTTP %s)", type(exc).__name__, getattr(exc, "status_code", None))
            yield event("error", content="Unable to complete this itinerary. Please retry.")

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
