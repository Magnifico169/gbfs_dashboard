"""Сравнение представлений экрана оператора. Храним подписи блоков и видимые счётчики."""

from collections import OrderedDict
from hashlib import sha256

from fastapi.responses import JSONResponse, Response


def signature(value):
    return sha256(repr(value).encode()).hexdigest()


def station_count(row):
    state = row["state"]
    if row["quality"] != "fresh":
        return "Нет свежих данных"
    if not state["is_installed"] or not state["is_renting"]:
        return "Аренда недоступна"
    return f"{state['bikes_available']} шт."


class BoardVersions:
    def __init__(self):
        self.versions = OrderedDict()
        self.responses = OrderedDict()

    def remember(self, key, response):
        if key and response is not None:
            self.responses[key] = response
            if len(self.responses) > 64:
                self.responses.popitem(last=False)
        return response

    def update(self, ctx, client_version, templates):
        scope = (
            ctx["access"],
            ctx["system"]["id"],
            ctx["system"]["timezone"],
            tuple(sorted(ctx["board_filters"].items())),
            ctx["q"],
            ctx["problems"],
            ctx["page"],
        )
        labels = ctx["live_labels"]
        catalog = ctx["chart_stations"]
        rows = ctx["rows"]
        # При переходе между пустой страницей и таблицей меняется сама разметка.
        layout = signature(value=(scope, bool(rows), bool(catalog), ctx["station"] is not None))
        options = {
            r["station_id"]: (labels[r["station_id"]], r.get("address") or "") for r in catalog
        }
        counts = {r["station_id"]: station_count(row=r) for r in catalog}
        markers = {r["station_id"]: r for r in ctx["map_data"]}
        order = [r["station_id"] for r in rows]
        fields = {
            "layout": layout,
            "options": options,
            "matched": ctx["matched"],
            "counts": counts,
            "order": order,
            "markers": {k: signature(value=v) for k, v in markers.items()},
            "rows": {
                r["station_id"]: signature(
                    value=(
                        options[r["station_id"]],
                        r["state"].get("bikes_available"),
                        r.get("capacity"),
                        r["quality"],
                        r["issue"],
                        r["badge_severity"],
                    )
                )
                for r in rows
            },
            "times": {
                r["station_id"]: (r["state"].get("checked_at"), r["state"].get("reported_at"))
                for r in rows
            },
            "as_of": ctx["snapshot"]["as_of"],
            "attention": signature(value=ctx["live_attention"]),
            "events": signature(
                value=[(event, labels.get(event["station_id"])) for event in ctx["events"]]
            ),
            "load": signature(value=ctx["current_load"]),
            "summary": signature(value=(ctx["station"], ctx.get("nearby"))),
            "overview": (ctx["available"], ctx["fresh_count"], ctx["return_slots"], ctx["count"]),
        }
        version = signature(value=fields)
        previous = self.versions.get(client_version)
        self.versions[version] = fields
        self.versions.move_to_end(version)
        if len(self.versions) > 256:
            self.versions.popitem(last=False)
        ctx["board_version"] = version
        ctx["station_counts"] = counts
        if not previous or previous["layout"] != layout:
            return None
        if version == client_version:
            return Response(status_code=204)

        def render(name, **extra):
            return templates.env.get_template(name).render(ctx, **extra)

        def changed(group, key):
            return previous[group].get(key) != fields[group][key]

        result = {
            "base": client_version,
            "version": version,
            "as_of": fields["as_of"],
            "counts": {k: v for k, v in counts.items() if changed(group="counts", key=k)},
            "markers": [v for k, v in markers.items() if changed(group="markers", key=k)],
            "removed": sorted(previous["markers"].keys() - markers.keys()),
            "rows": {
                r["station_id"]: render(name="operator_row.html", row=r)
                for r in rows
                if changed(group="rows", key=r["station_id"])
            },
            "times": {
                k: [
                    checked,
                    reported,
                    templates.env.filters["clock"](reported, ctx["system"]["timezone"]),
                ]
                for k, (checked, reported) in fields["times"].items()
                if changed(group="times", key=k)
            },
        }
        if options != previous["options"]:
            result["options"] = {
                k: [*v, counts[k]] for k, v in options.items() if changed(group="options", key=k)
            }
            result["deleted"] = sorted(previous["options"].keys() - options.keys())
        if previous["matched"] != fields["matched"]:
            result["matched"] = fields["matched"]
            result["pagination"] = render(name="operator_pagination.html")
        if previous["order"] != order:
            result["order"] = order
        for key, name in (
            ("load", "current_load.html"),
            ("summary", "station.html"),
            ("events", "events.html"),
            ("attention", "operator_attention.html"),
        ):
            if fields[key] != previous[key]:
                result[key] = render(name=name)
        if fields["overview"] != previous["overview"] or fields["as_of"] != previous["as_of"]:
            result["overview"] = render(name="operator_overview.html")
        return JSONResponse(content=result)
