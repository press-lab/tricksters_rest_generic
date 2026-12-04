import asyncio
import logging
import bot

original_run = bot.event_engine.EventEngine.run

async def run_with_today(self):
    await self.client.wait_until_ready()
    for channel_id in self.cfg.channel_ids:
        await self.tick(channel_id)
        if self.active(channel_id) is None:
            ev = await self.start_now(channel_id)
            logging.getLogger('daily-startup').info('Started requested daily event #%s: %s with %s, day %s', ev.id, ev.format_name, ev.host, ev.day)
        else:
            ev = self.active(channel_id)
            logging.getLogger('daily-startup').info('Daily event already running #%s: %s with %s, day %s', ev.id, ev.format_name, ev.host, ev.day)
    await original_run(self)

bot.event_engine.EventEngine.run = run_with_today
bot.bot.run(bot.settings.discord_token)
