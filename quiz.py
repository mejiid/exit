import logging
import os
import random
import time

from dataclasses import dataclass
from typing import Dict, List, Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
	Application,
	ApplicationBuilder,
	CommandHandler,
	ContextTypes,
	PollAnswerHandler,
)


@dataclass(frozen=True)
class QuizQuestion:
	question: str
	options: List[str]
	correct_option_id: int
	explanation: Optional[str] = None


QUESTION_BANK: List[QuizQuestion] = [
	QuizQuestion(
		question="Python: What does `len([1, 2, 3])` return?",
		options=["2", "3", "4", "Error"],
		correct_option_id=1,
		explanation="`len()` returns the number of items in the list: 3.",
	),
	QuizQuestion(
		question="Git: Which command creates a new branch named `feature` and switches to it?",
		options=["git branch feature", "git checkout feature", "git checkout -b feature", "git switch"],
		correct_option_id=2,
		explanation="`git checkout -b feature` creates and checks out the branch.",
	),
	QuizQuestion(
		question="HTTP: Which status code means 'Not Found'?",
		options=["200", "301", "404", "500"],
		correct_option_id=2,
		explanation="404 is returned when a resource cannot be found.",
	),
	QuizQuestion(
		question="Databases: Which SQL clause filters rows before aggregation?",
		options=["WHERE", "HAVING", "ORDER BY", "GROUP BY"],
		correct_option_id=0,
		explanation="`WHERE` filters rows before grouping/aggregation; `HAVING` filters after.",
	),
	QuizQuestion(
		question="Linux: Which command prints the current working directory?",
		options=["pwd", "cd", "ls", "whoami"],
		correct_option_id=0,
		explanation="`pwd` prints the present working directory.",
	),
	QuizQuestion(
		question="Networking: What does DNS primarily do?",
		options=[
			"Encrypts network traffic",
			"Translates domain names to IP addresses",
			"Allocates IP addresses dynamically",
			"Routes packets between networks",
		],
		correct_option_id=1,
		explanation="DNS resolves names (like example.com) to IP addresses.",
	),
]


TIME_LIMIT_SECONDS = 20  # Telegram requires 5..600 for open_period


# bot_data keys
POLL_REGISTRY_KEY = "poll_registry"
TIMEOUT_JOB_PREFIX = "poll_timeout:"


class PollEntry(Dict[str, object]):
	pass


# poll_id -> {
#   chat_id, message_id, correct_option_id, explanation,
#   scored_user_ids, target_user_id, is_private, sent_monotonic
# }
PollRegistry = Dict[str, PollEntry]


def _get_registry(application: Application) -> PollRegistry:
	registry = application.bot_data.get(POLL_REGISTRY_KEY)
	if registry is None:
		registry = {}
		application.bot_data[POLL_REGISTRY_KEY] = registry
	return registry


def _init_user_state(context: ContextTypes.DEFAULT_TYPE) -> None:
	context.user_data.setdefault("score", 0)
	context.user_data.setdefault("answered", 0)
	context.user_data.setdefault("remaining_question_ids", list(range(len(QUESTION_BANK))))
	context.user_data.setdefault("active_poll_id", None)


def _pick_question_index(context: ContextTypes.DEFAULT_TYPE) -> int:
	remaining: List[int] = context.user_data.get("remaining_question_ids")
	if not remaining:
		remaining = list(range(len(QUESTION_BANK)))
		random.shuffle(remaining)
		context.user_data["remaining_question_ids"] = remaining
	return remaining.pop()


def _is_private_chat(update: Update) -> bool:
	chat = update.effective_chat
	return bool(chat and getattr(chat, "type", None) == "private")


def _get_user_store(application: Application, user_id: int) -> Dict[str, object]:
	store = application.user_data.get(user_id)
	if store is None:
		application.user_data[user_id] = {}
		store = application.user_data[user_id]
	return store


async def _send_next_question(
	*,
	chat_id: int,
	reply_to_message_id: Optional[int],
	user_id: int,
	is_private: bool,
	context: ContextTypes.DEFAULT_TYPE,
) -> None:
	# For private chats: ensure only one active question at a time.
	if is_private:
		user_store = _get_user_store(context.application, user_id)
		active_poll_id = user_store.get("active_poll_id")
		if active_poll_id:
			await context.bot.send_message(
				chat_id=chat_id,
				text="You already have an active question. Answer it first.",
				reply_to_message_id=reply_to_message_id,
			)
			return

	# Pick a question using that user's per-user state.
	user_store = _get_user_store(context.application, user_id)
	# Mirror the same defaults we keep in context.user_data (but without needing an Update)
	user_store.setdefault("score", 0)
	user_store.setdefault("answered", 0)
	user_store.setdefault("remaining_question_ids", list(range(len(QUESTION_BANK))))
	user_store.setdefault("active_poll_id", None)

	remaining = user_store.get("remaining_question_ids")
	if not isinstance(remaining, list) or not remaining:
		remaining = list(range(len(QUESTION_BANK)))
		random.shuffle(remaining)
		user_store["remaining_question_ids"] = remaining
	question_index = remaining.pop()
	question = QUESTION_BANK[question_index]

	sent = await context.bot.send_poll(
		chat_id=chat_id,
		question=f"{question.question} (⏱ {TIME_LIMIT_SECONDS}s)",
		options=question.options,
		type="quiz",
		correct_option_id=question.correct_option_id,
		is_anonymous=False,
		allows_multiple_answers=False,
		open_period=TIME_LIMIT_SECONDS,
		reply_to_message_id=reply_to_message_id,
	)

	if sent.poll is None:
		return

	registry = _get_registry(context.application)
	registry[sent.poll.id] = {
		"chat_id": chat_id,
		"message_id": sent.message_id,
		"correct_option_id": question.correct_option_id,
		"explanation": question.explanation or "",
		"scored_user_ids": set(),
		"target_user_id": user_id,
		"is_private": is_private,
		"sent_monotonic": time.monotonic(),
	}

	if is_private:
		user_store["active_poll_id"] = sent.poll.id
		# Schedule a timeout message + next question if user doesn't answer in time.
		context.job_queue.run_once(
			_on_timeout,
			when=TIME_LIMIT_SECONDS + 1,
			data={"poll_id": sent.poll.id, "user_id": user_id},
			name=f"{TIMEOUT_JOB_PREFIX}{sent.poll.id}",
		)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	_init_user_state(context)

	text = (
		"Welcome! I’m a quiz bot.\n\n"
		"Commands:\n"
		"- /quiz — get a quiz question\n"
		"- /score — show your score\n"
		"- /reset — reset your score\n"
		"- /help — show help\n"
	)
	await update.effective_message.reply_text(text)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	_init_user_state(context)
	await update.effective_message.reply_text(
		"Use /quiz to get a question as a Telegram Quiz Poll. "
		"When you answer, I’ll keep score. Use /score anytime."
	)


async def score(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	_init_user_state(context)
	score_value = context.user_data["score"]
	answered = context.user_data["answered"]
	await update.effective_message.reply_text(f"Score: {score_value} / {answered}")


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	context.user_data.clear()
	_init_user_state(context)
	await update.effective_message.reply_text("Reset done. Use /quiz to start again.")


async def quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	_init_user_state(context)

	if update.effective_chat is None or update.effective_user is None:
		return

	is_private = _is_private_chat(update)
	await _send_next_question(
		chat_id=update.effective_chat.id,
		reply_to_message_id=update.effective_message.id if update.effective_message else None,
		user_id=update.effective_user.id,
		is_private=is_private,
		context=context,
	)


async def on_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	if update.poll_answer is None:
		return

	poll_id = update.poll_answer.poll_id
	chosen = update.poll_answer.option_ids
	user = update.poll_answer.user

	registry = _get_registry(context.application)
	entry = registry.get(poll_id)
	if entry is None:
		# Poll wasn't created by this process (or registry was cleared). Ignore.
		return

	chat_id = int(entry["chat_id"])
	message_id = int(entry["message_id"])
	correct_option_id = int(entry["correct_option_id"])
	explanation = str(entry.get("explanation", ""))
	is_private = bool(entry.get("is_private", False))
	target_user_id = int(entry.get("target_user_id", 0) or 0)
	sent_monotonic = float(entry.get("sent_monotonic", 0.0) or 0.0)

	scored_user_ids = entry.get("scored_user_ids")
	if not isinstance(scored_user_ids, set):
		scored_user_ids = set()
		entry["scored_user_ids"] = scored_user_ids

	# Prevent double-scoring if a user changes their poll answer.
	if user.id in scored_user_ids:
		return

	# Update per-user score.
	# PollAnswer updates don't carry chat context, so we message the original chat.
	_init_user_state(context)
	context.user_data["answered"] += 1

	is_correct = (len(chosen) == 1) and (chosen[0] == correct_option_id)
	if is_correct:
		context.user_data["score"] += 1

	scored_user_ids.add(user.id)

	verdict = "✅ Correct" if is_correct else "❌ Wrong"
	elapsed_s = None
	if sent_monotonic > 0:
		elapsed_s = max(0.0, time.monotonic() - sent_monotonic)
	details = explanation.strip()
	text = (
		f"{verdict}\n"
		f"User: {user.mention_html()}\n"
		f"Score: {context.user_data['score']} / {context.user_data['answered']}"
	)
	if elapsed_s is not None:
		text += f"\nTime: {elapsed_s:.1f}s"
	if details:
		text += f"\n\n<i>{details}</i>"
	text += "\n\nNext question coming up…"

	await context.bot.send_message(
		chat_id=chat_id,
		text=text,
		parse_mode=ParseMode.HTML,
		reply_to_message_id=message_id,
		disable_web_page_preview=True,
	)

	# For private chats: clear active poll + cancel timeout + auto-send next question.
	if is_private and target_user_id == user.id:
		context.user_data["active_poll_id"] = None
		job = context.job_queue.get_jobs_by_name(f"{TIMEOUT_JOB_PREFIX}{poll_id}")
		for j in job:
			j.schedule_removal()
		registry.pop(poll_id, None)
		await _send_next_question(
			chat_id=chat_id,
			reply_to_message_id=None,
			user_id=user.id,
			is_private=True,
			context=context,
		)

	# For group chats: keep poll entry to allow other users to answer too.


async def _on_timeout(context: ContextTypes.DEFAULT_TYPE) -> None:
	data = getattr(context.job, "data", None) if getattr(context, "job", None) else None
	if not isinstance(data, dict):
		return

	poll_id = str(data.get("poll_id", ""))
	user_id = int(data.get("user_id", 0) or 0)
	if not poll_id or not user_id:
		return

	registry = _get_registry(context.application)
	entry = registry.get(poll_id)
	if entry is None:
		return

	# Only enforce timeouts for private quizzes.
	is_private = bool(entry.get("is_private", False))
	if not is_private:
		return

	chat_id = int(entry["chat_id"])
	message_id = int(entry["message_id"])
	scored_user_ids = entry.get("scored_user_ids")
	if not isinstance(scored_user_ids, set):
		scored_user_ids = set()
		entry["scored_user_ids"] = scored_user_ids

	# If user already answered, do nothing.
	if user_id in scored_user_ids:
		return

	# Mark as answered (timeout) for that user.
	user_store = _get_user_store(context.application, user_id)
	user_store.setdefault("score", 0)
	user_store.setdefault("answered", 0)
	user_store.setdefault("remaining_question_ids", list(range(len(QUESTION_BANK))))
	user_store["answered"] = int(user_store.get("answered", 0) or 0) + 1
	user_store["active_poll_id"] = None

	scored_user_ids.add(user_id)

	await context.bot.send_message(
		chat_id=chat_id,
		text=f"⏰ Time’s up!\nScore: {user_store['score']} / {user_store['answered']}\n\nNext question coming up…",
		reply_to_message_id=message_id,
	)

	registry.pop(poll_id, None)
	await _send_next_question(
		chat_id=chat_id,
		reply_to_message_id=None,
		user_id=user_id,
		is_private=True,
		context=context,
	)


def main() -> None:
	logging.basicConfig(
		format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
		level=logging.INFO,
	)

	# Optional: load environment variables from a local .env file.
	# (Useful on Windows so you don't need to set $env:... every time.)
	try:
		from dotenv import load_dotenv  # type: ignore

		load_dotenv()
	except ImportError:
		pass

	token = os.environ.get("TELEGRAM_BOT_TOKEN")
	if not token:
		raise SystemExit(
			"Missing TELEGRAM_BOT_TOKEN environment variable. "
			"Set it and re-run, e.g. PowerShell: $env:TELEGRAM_BOT_TOKEN='...'; python quiz.py"
		)

	app = ApplicationBuilder().token(token).build()
	app.add_handler(CommandHandler(["start"], start))
	app.add_handler(CommandHandler(["help"], help_cmd))
	app.add_handler(CommandHandler(["quiz", "q"], quiz))
	app.add_handler(CommandHandler(["score"], score))
	app.add_handler(CommandHandler(["reset"], reset))
	app.add_handler(PollAnswerHandler(on_poll_answer))

	app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
	main()
