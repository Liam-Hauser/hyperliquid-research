from research.basis.universe import discover_markets


class FakeClient:
    def perp_dexs(self):
        return [None, {"name": "xyz"}, {"name": "km"}]

    def meta_and_asset_ctxs(self, dex):
        if dex == "xyz":
            meta = {"universe": [
                {"name": "xyz:SP500", "szDecimals": 3},                     # live: isDelisted key ABSENT
                {"name": "xyz:DEAD", "szDecimals": 1, "isDelisted": True},
                {"name": "xyz:QUIET", "szDecimals": 2},                     # not delisted but zero volume
            ]}
            ctxs = [{"dayNtlVlm": "275000000", "openInterest": "44000", "markPx": "7700"},
                    {"dayNtlVlm": "0", "openInterest": "0", "markPx": "1"},
                    {"dayNtlVlm": "0", "openInterest": "5", "markPx": "2"}]
        else:
            meta = {"universe": [
                {"name": "km:US500", "szDecimals": 2, "isDelisted": True},
                {"name": "BTC", "szDecimals": 5},                            # no dex prefix -> skipped
            ]}
            ctxs = [{"dayNtlVlm": "0", "openInterest": "0", "markPx": "750"},
                    {"dayNtlVlm": "9", "openInterest": "1", "markPx": "1"}]
        return [meta, ctxs]


def test_default_returns_only_live_markets_and_reads_absent_isdelisted_as_false():
    ms = discover_markets(FakeClient())
    assert [m.name for m in ms] == ["xyz:SP500"]
    m = ms[0]
    assert (m.dex, m.ticker, m.delisted, m.live, m.sz_decimals) == ("xyz", "SP500", False, True, 3)
    assert m.day_ntl_vlm == 275_000_000.0
    assert m.open_interest_usd == 44_000 * 7_700


def test_include_delisted_adds_delisted_and_quiet_markets_with_correct_flags():
    ms = {m.name: m for m in discover_markets(FakeClient(), include_delisted=True)}
    assert set(ms) == {"xyz:SP500", "xyz:DEAD", "xyz:QUIET", "km:US500"}
    assert ms["km:US500"].delisted is True and ms["km:US500"].live is False
    assert ms["xyz:QUIET"].delisted is False and ms["xyz:QUIET"].live is False   # zero volume = not live


def test_native_placeholder_and_unprefixed_names_are_skipped():
    names = [m.name for m in discover_markets(FakeClient(), include_delisted=True)]
    assert "BTC" not in names
