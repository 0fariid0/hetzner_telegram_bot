"""Offline regression tests. No real API calls or credentials."""
import os
import logging
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch, AsyncMock, Mock
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
with patch.dict(os.environ, {"HETZNER_PROJECTS_B64":"","HETZNER_API_TOKEN":"","HETZNER_PRICE_KIND":"gross","BOT_TIMEZONE":"Asia/Tehran"}):
    import bot as b


def date(value):
    return datetime.fromisoformat(value).replace(tzinfo=ZoneInfo("Asia/Tehran"))


def price(value):
    return {"location":"fsn1", "price_monthly":{"gross":str(value),"net":str(value/2)}}


class Reports(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        loc = Obj(name="fsn1")
        created = date("2026-03-01")
        server = Obj(name="a&b", created=created, server_type=Obj(id=1,name="CX"),location=loc,backup_window="2-6")
        ip = Obj(type="ipv4", ip="192.0.2.1", created=date("2026-04-16"), location=loc,assignee_id=1)
        client = Mock()
        for key, items in dict(servers=[server], primary_ips=[ip], floating_ips=[], volumes=[],load_balancers=[],server_types=[]).items():
            getattr(client,key).get_all.return_value = items
        self.client = client
        self.project = dict(name="A<B",client=client)
        self.prices = dict(server_types=[dict(id=1,prices=[price(10)])],
                           primary_ips=[dict(type="ipv4",prices=[price(2)])],
                           server_backup=dict(percentage="20"))
        config = patch.multiple(b, MONTHLY_FILE=Path(tmp.name)/"settings.json",
                                ALLOWED_USER_ID="123", PROJECTS=[self.project],
                                _fetch_project_pricing=Mock(return_value=self.prices))
        config.start()
        self.addCleanup(config.stop)
        self.ctx=Obj(bot=AsyncMock(),user_data={})
        self.send=self.ctx.bot.send_message
        self.due=date("2026-04-30 23:55")

    async def test_year_boundary(self):
        due=date("2026-12-31 23:55")
        await b.monthly_job(self.ctx,due)
        await b.monthly_job(self.ctx,due)
        self.send.assert_awaited_once()
        self.assertEqual(b.read_monthly()["due"], "2027-01-31 23:55")

    async def test_network_menu(self):
        self.client.servers.get_by_id.return_value=Obj(name="one",id=4,public_net=None)
        q=await self.button("srv:network:0:4")
        keys=q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keys[0][0].callback_data,"srv:swappip:0:4")
        self.assertEqual(keys[-1][0].callback_data,"srv:open:0:4")

    def test_calendar(self):
        for day in ("2028-02-29","2027-02-28","2026-12-31","2026-04-30"):
            self.assertEqual(b.monthly_due(date(day)),date(day+" 23:55"))

    async def test_report(self):
        result, partial=await b.build_cost_report(self.due,b.PROJECTS,closing=True)
        self.assertIn("€13.00",result)
        self.assertIn("A&lt;B",result)
        self.assertIn("a&amp;b",result)
        self.assertFalse(partial)

    async def test_extra_resources(self):
        self.prices.update(volume={"price_per_gb_month":{"gross":".1"}},
                           load_balancer_types=[dict(id=5, prices=[price(5)])],
                           floating_ips=[dict(type="ipv6",prices=[price(3)])])
        created=date("2026-02-01")
        loc=Obj(name="fsn1")
        self.client.volumes.get_all.return_value=[Obj(name="vol",size=10,created=created)]
        self.client.load_balancers.get_all.return_value=[Obj(name="lb",load_balancer_type=Obj(id=5),location=loc,created=created)]
        self.client.floating_ips.get_all.return_value=[Obj(ip="::1",type="ipv6",home_location=loc,created=created)]
        totals,_,warnings=b.project_cost(self.project,self.due)
        self.assertEqual(warnings,[])
        self.assertEqual(totals[2],{"EUR":22})

    async def test_partial(self):
        self.client.primary_ips.get_all.side_effect=TimeoutError
        for _ in range(2):
            await b.monthly_job(self.ctx,self.due)
        self.send.assert_not_awaited()
        await b.monthly_job(self.ctx,self.due)
        self.assertIn("⚠️",self.send.await_args.kwargs["text"])
        self.assertIn("€12.00",self.send.await_args.kwargs["text"])

    async def test_restart(self):
        await b.monthly_job(self.ctx,date("2026-04-30 23:54"))
        self.send.assert_not_awaited()
        await b.monthly_job(self.ctx,date("2026-05-01"))
        await b.monthly_job(self.ctx,date("2026-05-02"))
        self.send.assert_awaited_once()
        self.assertEqual(self.send.await_args.kwargs["chat_id"],123)
        self.assertEqual(b.read_monthly()["due"],"2026-05-31 23:55")
        self.assertIn("2026/04",b.read_monthly()["archive"][0])

    async def test_retry_pages(self):
        self.send.side_effect=[None, TimeoutError(), None]
        with patch.object(b,"build_cost_report",AsyncMock(return_value=("a"*3000+"\n"+"b"*2000,False))):
            await b.monthly_job(self.ctx,self.due)
        self.assertEqual(b.read_monthly()["index"],1)
        await b.monthly_job(self.ctx,self.due)
        self.assertEqual([x.kwargs["text"][0] for x in self.send.await_args_list],["a","b","b"])
        self.assertNotIn("pending",b.read_monthly())

    async def button(self,data,uid=123):
        query=AsyncMock()
        query.data=data
        await b.callbacks(Obj(callback_query=query,effective_user=Obj(id=uid)),self.ctx)
        return query

    async def test_switch(self):
        await self.button("monthly:off",456)
        self.assertTrue(b.read_monthly()["enabled"])
        await self.button("monthly:off")
        await b.monthly_job(self.ctx,self.due)
        self.send.assert_not_awaited()
        self.assertFalse(b.read_monthly()["enabled"])
        await self.button("monthly:on")
        self.assertTrue(b.read_monthly()["enabled"])

    async def test_preview_project(self):
        q = await self.button("cost:preview")
        self.assertIn("پیش‌نمایش",q.edit_message_text.await_args.args[0])
        self.assertFalse(b.MONTHLY_FILE.exists())
        with patch.object(b,"PROJECTS",[self.project,dict(name="other")]):
            q=await self.button("cost:project:0")
            self.assertNotIn("other",q.edit_message_text.await_args.args[0])
            self.assertIn("A&lt;B",q.edit_message_text.await_args.args[0])

    async def test_no_price(self):
        self.prices.clear()
        text,partial=await b.build_cost_report(self.due,b.PROJECTS)
        self.assertTrue(partial)
        self.assertIn("نامشخص",text)
        self.assertNotIn("€0.00",text)

    def test_cap(self):
        self.assertEqual(b._resource_cost_to_month_end(None,10,1,self.due),10)
        self.assertEqual(b._resource_cost_to_month_end(date("2026-05-01"),10,1,self.due),0)


if __name__=="__main__":
    unittest.main()
