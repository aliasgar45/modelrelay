"""A stand-in embedding model for the child process. Must not import FAISS."""

import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor

import numpy as np

from app import embedder
from app.embedder import ProcessEmbedder


class FakeModel:
    max_seq_length = 8

    def tokenizer(self, text):
        return {"input_ids": text.split()}

    def encode(self, text, **_):
        if text == "crash":
            os._exit(1)
        return np.array([1.0, 0.0], dtype=np.float32)


def load_fake_model():
    embedder._model = FakeModel()


class FakeProcessEmbedder(ProcessEmbedder):
    def _new_executor(self):
        return ProcessPoolExecutor(
            1, mp_context=multiprocessing.get_context("spawn"), initializer=load_fake_model
        )
