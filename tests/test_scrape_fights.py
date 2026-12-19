import bs4

from panoctagon.ufc.scrape.fights import get_list_of_fights


def _event_page(rows: str) -> bs4.BeautifulSoup:
    return bs4.BeautifulSoup(
        f"<html><body><table><tbody>{rows}</tbody></table></body></html>",
        "html.parser",
    )


def test_get_list_of_fights_reads_current_data_href_rows() -> None:
    soup = _event_page(
        """
        <tr class="row-clickable" data-href="/fight-details/fc11508eb5ae83b0">
            <td><a href="/fight-details/fc11508eb5ae83b0">Win</a></td>
        </tr>
        <tr class="row-clickable" data-href="/fight-details/5a4802117b3f5fc3">
            <td><a href="/fight-details/5a4802117b3f5fc3">Loss</a></td>
        </tr>
        """
    )
    assert get_list_of_fights(soup) == ["fc11508eb5ae83b0", "5a4802117b3f5fc3"]


def test_get_list_of_fights_still_reads_legacy_data_link_rows() -> None:
    soup = _event_page('<tr data-link="http://www.ufcstats.com/fight-details/abc123"></tr>')
    assert get_list_of_fights(soup) == ["abc123"]


def test_get_list_of_fights_falls_back_to_anchor_hrefs_without_duplicates() -> None:
    soup = _event_page(
        """
        <tr>
            <td><a href="/fight-details/abc123">Fighter One</a></td>
            <td><a href="/fight-details/abc123">Fighter Two</a></td>
        </tr>
        """
    )
    assert get_list_of_fights(soup) == ["abc123"]


def test_get_list_of_fights_ignores_non_fight_links() -> None:
    soup = _event_page(
        '<tr data-href="/event-details/abc123"><td><a href="/fighters/abc">Fighter</a></td></tr>'
    )
    assert get_list_of_fights(soup) == []
