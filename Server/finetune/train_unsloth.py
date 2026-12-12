# LoRA fine-tune of a small Qwen3.5 model on your Ace Combat dataset.
# RUN THIS ON A PC WITH AN NVIDIA GPU OR IN GOOGLE COLAB - NOT ON THE PI.
# (0.8B needs about 3 GB of GPU memory, 2B about 5 GB, according to Unsloth.)
#
# Adapted from Unsloth's official Qwen3.5 text fine-tuning example
# (https://unsloth.ai/docs/models/qwen3.5/fine-tune). It was not run while this
# project was written, so if a name has changed, compare with that page.
#
#   pip install unsloth          (Unsloth's docs say Qwen3.5 needs transformers v5)
#   python3 build_dataset.py     (creates train.jsonl - run it on the Pi or the PC)
#   python3 train_unsloth.py
#   -> copy ace-lora-gguf/*.gguf to the Pi's ~/models/ and re-link current.gguf
from datasets import load_dataset
from trl import SFTConfig, SFTTrainer
from unsloth import FastLanguageModel

BASE_MODEL = "Qwen/Qwen3.5-0.8B"   # or "Qwen/Qwen3.5-2B"
MAX_SEQ = 1024                       # our prompts are short; short = faster training

model, tokenizer = FastLanguageModel.from_pretrained(
    model_name=BASE_MODEL,
    max_seq_length=MAX_SEQ,
    load_in_4bit=False,    # Unsloth advises against 4-bit QLoRA for Qwen3.5
    load_in_16bit=True,
    full_finetuning=False,
)
model = FastLanguageModel.get_peft_model(
    model,
    r=16,
    target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    lora_alpha=16,
    lora_dropout=0,
    bias="none",
    use_gradient_checkpointing="unsloth",
    random_state=3407,
    max_seq_length=MAX_SEQ,
)

ds = load_dataset("json", data_files="train.jsonl", split="train")
ds = ds.map(lambda ex: {"text": tokenizer.apply_chat_template(ex["messages"], tokenize=False)})

trainer = SFTTrainer(
    model=model,
    tokenizer=tokenizer,
    train_dataset=ds,
    args=SFTConfig(
        dataset_text_field="text",
        per_device_train_batch_size=1,
        gradient_accumulation_steps=4,
        warmup_steps=10,
        num_train_epochs=3,      # small dataset -> a few epochs; watch the loss, stop if it nears 0
        learning_rate=2e-4,
        logging_steps=1,
        optim="adamw_8bit",
        seed=3407,
        output_dir="outputs",
    ),
)
trainer.train()

# Merge LoRA + quantize to the same format the Pi uses.
model.save_pretrained_gguf("ace-lora-gguf", tokenizer, quantization_method="q4_k_m")
print("Done: copy the .gguf from ace-lora-gguf/ to the Pi")
