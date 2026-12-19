import datetime
import re
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import bs4
import requests
from sqlmodel import Session, col, select, text

from panoctagon.common import (
    create_header,
    get_engine,
    get_table_rows,
    get_with_bot_challenge,
    scrape_page,
)
from panoctagon.enums import Symbols
from panoctagon.models import ScrapingConfig, ScrapingWriteResult
from panoctagon.tables import UFCEvent


@dataclass
class EventToParse:
    uid: str
    i: int
    n_events: int
    base_dir: Path


@dataclass
class FightScrapingResult:
    event: EventToParse
    success: bool
    n_fight_links: Optional[int]
    write: Optional[list[ScrapingWriteResult]]
    message: Optional[str]


def get_events_needing_refresh(base_dir: Path, months: int = 6) -> list[str]:
    today = datetime.date.today()
    cutoff = (today - datetime.timedelta(days=months * 30)).isoformat()
    engine = get_engine()
    query = text("""
        SELECT e.event_uid
        FROM ufc_events e
        JOIN ufc_fights f ON e.event_uid = f.event_uid
        WHERE e.event_date >= :cutoff
          AND e.event_date <= :today
        GROUP BY e.event_uid
        HAVING avg(CASE WHEN f.fighter1_result IS NOT NULL THEN 1.0 ELSE 0.0 END) < 0.5
    """)
    with Session(engine) as session:
        uids = [
            row[0]
            for row in session.execute(
                query, params={"cutoff": cutoff, "today": today.isoformat()}
            ).all()
        ]

    for uid in uids:
        for html_file in base_dir.glob(f"{uid}_*.html"):
            html_file.unlink()

    if uids:
        print(f"Found {len(uids)} completed events needing refresh (scraped while upcoming)")

    return uids


def read_event_uids(force_run: bool, base_dir: Path) -> list[str]:
    if force_run:
        cmd = select(UFCEvent.event_uid)
    else:
        cmd = select(UFCEvent.event_uid).where(col(UFCEvent.downloaded_ts).is_(None))

    engine = get_engine()
    with Session(engine) as session:
        uids = session.exec(cmd).all()

    all_uids = list(uids)
    if not force_run:
        refresh_uids = get_events_needing_refresh(base_dir)
        all_uids = list(dict.fromkeys(all_uids + refresh_uids))

    return all_uids


def get_list_of_fights(soup: bs4.BeautifulSoup) -> list[str]:
    table_rows = get_table_rows(soup)
    fight_uids: list[str] = []

    for table in table_rows:
        for row in table:
            link = row.get("data-href") or row.get("data-link")
            if link is None:
                anchor = row.find("a", href=re.compile(r"/fight-details/"))
                if anchor is not None:
                    link = anchor.get("href")
            if link is None or "fight-details" not in str(link):
                continue

            fight_uid = str(link).split("/")[-1]
            if fight_uid and fight_uid not in fight_uids:
                fight_uids.append(fight_uid)
    return fight_uids


@dataclass
class FightUidResult:
    success: bool
    uids: Optional[list[str]]
    message: Optional[str]


def get_fight_uids(
    event: EventToParse, session: Optional[requests.Session] = None
) -> FightUidResult:
    url = f"http://www.ufcstats.com/event-details/{event.uid}"
    success = False
    event_attempts = 0
    max_attempts = 5

    fetch_session = session or requests.Session()
    response = None
    while not success and event_attempts < max_attempts:
        response = get_with_bot_challenge(url, session=fetch_session)
        success = response.status_code == 200
        time.sleep(1)

    if not success or response is None:
        return FightUidResult(success=False, uids=None, message="could not load page")

    soup = bs4.BeautifulSoup(response.content, "html.parser")
    try:
        fight_uids = get_list_of_fights(soup)
    except IndexError as e:
        print(e)
        return FightUidResult(success=False, uids=None, message="html parsing error")

    return FightUidResult(success=True, uids=fight_uids, message=None)


def get_fights_from_event(
    event: EventToParse, force: bool, session: Optional[requests.Session] = None
) -> FightScrapingResult:
    header_title = f"[{event.i:03d}/{event.n_events:03d}] {event.uid}"
    downloads = [i.stem for i in event.base_dir.glob("*.html")]
    downloaded_events = sorted(set([i.split("_")[0] for i in downloads]))

    if event.uid in downloaded_events and not force:
        return FightScrapingResult(
            event=event,
            write=None,
            n_fight_links=None,
            success=True,
            message="event already downloaded",
        )

    fight_uid_result = get_fight_uids(event, session)
    if not fight_uid_result.success or fight_uid_result.uids is None:
        return FightScrapingResult(
            event=event,
            write=None,
            n_fight_links=None,
            success=fight_uid_result.success,
            message=fight_uid_result.message,
        )

    downloaded_fights = sorted(set([i.split("_")[-1].replace(".html", "") for i in downloads]))
    configs = [
        ScrapingConfig(
            uid=fight_uid,
            description="fight",
            base_url="http://www.ufcstats.com/fight-details",
            base_dir=event.base_dir,
            path=event.base_dir / f"{event.uid}_{idx:02d}_{fight_uid}.html",
        )
        for idx, fight_uid in enumerate(fight_uid_result.uids, start=1)
        if fight_uid not in downloaded_fights
    ]

    if len(configs) == 0:
        event_header = create_header(80, header_title, False, ".")
        print(event_header)
        write_result = ScrapingWriteResult(config=None, path=None, success=True, attempts=1)
        return FightScrapingResult(
            event=event,
            write=[write_result],
            n_fight_links=0,
            success=True,
            message="no files to download",
        )

    write_results = [scrape_page(config, session=session) for config in configs]
    bad_writes = [i for i in write_results if not i.success]

    fights_deleted = len(bad_writes)
    fights_downloaded = len(write_results) - fights_deleted

    results = f"{Symbols.DOWN_ARROW.value} {fights_downloaded:02d} | {Symbols.DELETED.value} {fights_deleted:02d}"
    event_header = create_header(80, header_title + " | " + results, False, " ")
    print(event_header)
    message = None
    if len(bad_writes) > 0:
        message = f"{len(bad_writes)} fights failed to download"

        for bad_write in bad_writes:
            if bad_write.config is None or bad_write.path is None:
                continue
            print(f"deleting {bad_write.config.uid}")
            if bad_write.path.exists():
                bad_write.path.unlink()

    success = len(write_results) == len(configs) and len(bad_writes) == 0
    return FightScrapingResult(
        event=event,
        write=write_results,
        n_fight_links=len(configs),
        success=success,
        message=message,
    )


def scrape_fights_parallel(
    events_to_parse: list[EventToParse], force: bool, max_workers: int = 8
) -> list[FightScrapingResult]:
    results = []
    with requests.Session() as session:
        with ProcessPoolExecutor(max_workers=max_workers) as executor:
            future_to_event = {
                executor.submit(get_fights_from_event, event, force, session): event
                for event in events_to_parse
            }

            for future in as_completed(future_to_event):
                result = future.result()
                results.append(result)

    return results
