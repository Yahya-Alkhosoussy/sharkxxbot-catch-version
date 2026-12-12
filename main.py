import asyncio
import os
import random
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from twitchAPI.chat import Chat, ChatCommand, ChatMessage, EventData
from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.oauth import UserAuthenticationStorageHelper
from twitchAPI.object.eventsub import StreamOnlineEvent
from twitchAPI.twitch import Twitch
from twitchAPI.type import AuthScope, ChatEvent

from fishing.fishing import Fishing
from sharkCatch.shark_catch import choose_shark_for_catch, compute_mood, feed_sharks, get_missing_shark_names, get_sharkpct
from sharkCatch.shark_db_interaction import (
    add_to_stream_count,
    catch_shark,
    get_feed_info,
    get_shark_fact,
    is_daily_catch_done,
    make_table,
    reward_coins,
)
from utils.core import get_full_path

load_dotenv()

CLIENT_ID = os.getenv("CLIENT_ID")
CLIENT_SECRET = os.getenv("CLIENT_SECRET")
USER_SCOPES = [AuthScope.CHAT_READ, AuthScope.CHAT_EDIT]
TARGET_CHANNELs = ["sharkocalypse"]
assert CLIENT_ID, "Client ID is none, check if ENV exists"
assert CLIENT_SECRET, "Client Secret is None, check if ENV exists"

FEED_LINES = [
    "you scatter fresh chum across the surface",
    "you toss a bucket of fish into the water",
    "you toss some pelicans into the water for the sharks to feed",
]

EMOJI_MOOD = {
    "hungry": "🥺",
    "neutral": "😐",
    "happy": "😊",
}


class SharkXXCatchBot:
    def __init__(self, app_id: str, app_secret: str, user_scope: list[AuthScope], target_channels: list[str]):
        self.app_id = app_id
        self.app_secret = app_secret
        self.user_scope = user_scope
        self.target_channels = target_channels
        # Given values during set up
        self.twitch: Twitch | None = None
        self.chat: Chat | None = None
        self.Fishing: Fishing | None = None
        self.eventsub: EventSubWebsocket | None = None

    async def setup(self):
        await make_table()

        if not Path("tokens").exists():
            Path("tokens").mkdir()

        # Non-redeem section
        self.twitch = await Twitch(self.app_id, self.app_secret)
        auth = UserAuthenticationStorageHelper(self.twitch, self.user_scope, Path("tokens/bot.json"))
        await auth.bind()

        self.eventsub = EventSubWebsocket(self.twitch)

        self.chat = await Chat(self.twitch)
        self.Fishing = Fishing(self.chat)  # after Chat is initialised so it is cleanly made
        self.eventsub.start()

    async def on_message(self, msg: ChatMessage):
        assert msg.room
        # print(f"in {msg.room.name}, {msg.user.name} said: {msg.text}")

    async def on_ready(self, ready_event: EventData):
        print("Bot is ready for work, joining channels")
        # join our target channel, if you want to join multiple, either call join for each individually
        # or even better pass a list of channels as the argument
        await ready_event.chat.join_room(self.target_channels)
        # you can do other bot initialization things in here
        print("Bot has joined the channels")

    async def sharkpct(self, cmd: ChatCommand):
        assert cmd.room
        user = cmd.user
        name = user.display_name
        twitch_id = user.id
        percentage, total_sharks, total_caught = await get_sharkpct(int(twitch_id))
        if percentage == 100.0:
            await cmd.reply(f"🎉 {name}, you've completed the SharkDex: 100% ({total_caught} / {total_sharks})")
            return

        missing = await get_missing_shark_names(int(twitch_id))
        body_2 = None
        if missing:
            body = f"{percentage:.1f}% complete ({total_caught} / {total_sharks}). Missing the following: "
            for shark in missing:
                if len(body + shark + ", ") <= 500:
                    body += shark + ", "
                else:
                    body_2 = "You've got more sharks missing"
                    break
        else:
            body = f"{percentage:.1f}% complete ({total_caught} / {total_sharks})."

        await cmd.reply(body)
        if body_2:
            await cmd.reply(body_2)

    async def feed(self, cmd: ChatCommand):
        assert cmd.room
        user = cmd.user
        name = user.display_name
        twitch_id = user.id
        info = await feed_sharks(int(twitch_id))
        if not info:
            await cmd.reply(
                f"{name}, I could not feed your sharks. You didn't link your twitch or you didn't do the tutorial on discord"
            )
            return

        mood = info[0]
        early_msg = info[1]
        extra = info[2]

        if mood is None:
            await cmd.reply(f"{name}, mood is somehow none, contact spiderbyte2007 and tell him what happened.")
            return

        face = EMOJI_MOOD[mood]
        feed_info = await get_feed_info(int(twitch_id))
        if not feed_info:
            streak = 0
        else:
            _, streak = feed_info

        throw_line = random.choice(FEED_LINES)

        if early_msg:
            await cmd.reply(
                f"🍽️ {name}, you already fed this stream. Current mood: {face} {mood.capitalize()} (streak: {streak})"
            )
            return
        else:
            await cmd.reply(f"🪣 {name}, {throw_line}. Mood now: {face} {mood.capitalize()} (streak: {streak}). {extra}")

    async def sharkstatus(self, cmd: ChatCommand):
        user = cmd.user
        name = user.name
        twitch_id = user.id
        feed_info = await get_feed_info(int(twitch_id))
        if not feed_info:
            await cmd.reply(
                f"{name}, I could not check on your sharks. "
                "You didn't link your twitch or you didn't do the tutorial on discord"
            )
            return
        last_fed, streak = feed_info
        mood = await compute_mood(last_fed, streak)
        face = EMOJI_MOOD[mood]
        when = "never" if not last_fed else last_fed
        delta = last_fed
        if delta >= 2:
            tail = f" (last fed {delta} days ago!)"
        elif delta == 1:
            tail = " (fed yesterday)"
        else:
            tail = " (fed today)"

        await cmd.reply(f"🧪 {name}'s tank — Mood: {face} {mood.capitalize()} | Feed streak: {streak} | Last fed: {when}{tail}")

    async def catchshark(self, cmd: ChatCommand):
        user = cmd.user
        name = user.name
        twitch_id = user.id
        if await is_daily_catch_done(int(twitch_id)):
            await cmd.reply(f"{name} You have already caught your shark for the day!")
            return

        shark_caught, rarity = await choose_shark_for_catch()
        coins_earned = await reward_coins(int(twitch_id), rarity, shark_caught)
        caught = await catch_shark(int(twitch_id), name, datetime.now(), shark_caught, rarity)
        fact = await get_shark_fact(shark_caught)
        if caught and fact:
            await cmd.reply(
                f"Congratulations {name}, you have caught a {rarity} {shark_caught} and earned {coins_earned} coins. {fact}"
            )
        elif caught:
            await cmd.reply(
                f"Congratulations {name}, you have caught a {rarity} {shark_caught} and earned {coins_earned} coins. No fact was found"  # noqa
            )
        else:
            await cmd.reply(f"{name}, I could not find your dex, did you link your twitch or do the tutorial on discord?")

    async def restart(self, cmd: ChatCommand):
        if cmd.user.name != "spiderbyte2007" or cmd.user.name == "sharkocalypse":
            await cmd.reply("Only spider can command me to restart")
            return

        os.environ["PATH"] = get_full_path()
        git_path = shutil.which("git")
        try:
            if not git_path:
                await cmd.reply("Cannot find git, try again later")
                return
            subprocess.run([git_path, "pull"], check=True)
            await cmd.reply("Pulled successfully")
            subprocess.run([sys.executable, "setup.py"], check=True)
            await cmd.reply("Successfully installed all dependencies")
        except subprocess.CalledProcessError as e:
            await cmd.reply(f"Failed, error: {e.stderr}")
        except Exception as e:
            await cmd.reply(f"Failed: Error {str(e)}")

        await cmd.send("Restarting now...")

        subprocess.Popen([sys.executable] + sys.argv)
        await self.close_bot()

    async def close_bot(self):
        assert self.chat, "chat is None"
        assert self.twitch, "twitch is None"
        self.chat.stop()
        await self.twitch.close()

    async def on_live(self, event: StreamOnlineEvent):
        # process stream live and count it
        await add_to_stream_count()

    async def run(self):
        await self.setup()
        # Making sure everything was set up properly
        assert self.chat, "chat is still None"
        assert self.twitch, "twitch is still None"
        assert self.Fishing, "Fishing is still None"
        assert self.eventsub, "Eventsub is still None"

        # listen to when the bot is done starting up and ready to join channels
        self.chat.register_event(ChatEvent.READY, self.on_ready)
        # listen to chat messages
        self.chat.register_event(ChatEvent.MESSAGE, self.on_message)
        # listen to commands
        self.chat.register_command("sharkpct", self.sharkpct)
        self.chat.register_command("shark%", self.sharkpct)

        self.chat.register_command("feed", self.feed)

        self.chat.register_command("sharkstatus", self.sharkstatus)
        self.chat.register_command("tank", self.sharkstatus)
        self.chat.register_command("mood", self.sharkstatus)

        self.chat.register_command("catchshark", self.catchshark)
        self.chat.register_command("sharkcatch", self.catchshark)

        self.chat.register_command("fish", self.Fishing.fishing_cmd)
        self.chat.register_command("Fish", self.Fishing.fishing_cmd)

        self.chat.register_command("restart", self.restart)

        # we are done with our setup, lets start this bot up!
        self.chat.start()

        await self.eventsub.listen_stream_online("1191017090", self.on_live)

        # lets run till we press enter in the console
        try:
            input("press ENTER to stop \n")
        finally:
            # now we can close the chat bot and the twitch api client
            await self.close_bot()


bot = SharkXXCatchBot(CLIENT_ID, CLIENT_SECRET, USER_SCOPES, TARGET_CHANNELs)
asyncio.run(bot.run())
