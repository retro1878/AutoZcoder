import os
from pathlib import Path

_root = Path(__file__).resolve().parent.parent
_out = os.environ.get('ZAI_OUTPUT_DIR') or (
    str(_root / '.local' / 'runtime' / 'generator-data') if (_root / '.git').is_dir() else 'output')

CONFIG = {
    'url': 'https://chat.z.ai/auth',
    'headless': False,
    'count': 1,
    'viewport_width': 1280,
    'viewport_height': 720,
    'timeout': 30000,
    'max_captcha_attempts': 15,
    'max_refresh_per_captcha': 3,
    'drag_base_steps': 50,
    'wait_after_drag': 2.0,
    'wait_after_refresh': 1.5,
    'min_hole_x_native': 50,
    'template_match_threshold': 0.12,
    'distance_voting_tolerance': 8.0,
    'min_confidence_threshold': 0.0,
    'calibration_offsets': [-4, -2, 2, 4, -6, 6, -8, 8],
    'auto_calibrate': False,
    'calibration_memory': 5,
    'enable_adaptive_offset': True,
    'enable_variance_method': True,
    'enable_cv2_gray': True,
    'enable_masked_match': True,      # alpha-masked correlation, the wisp specialist
    'masked_match_floor': 0.45,       # below this the match is noise, not a peak
    'vertical_band_margin': 0.10,     # band padding, as a fraction of bg height
    # Jev (TypeSafe System One) as an extra voter. Off by default: it needs a
    # relay key and it has not yet been measured against ground truth, so it
    # must not change behaviour until someone opts in.
    'jev_enabled': os.environ.get('ZAI_JEV_ENABLED', '0').strip() in ('1', 'true', 'yes', 'on'),
    'jev_url': os.environ.get('ZAI_JEV_URL', 'https://api.impossibl.com/v1/systemone'),
    'jev_key': os.environ.get('ZAI_JEV_KEY', ''),
    'jev_model': os.environ.get('ZAI_JEV_MODEL', 'typesafe-ai/jev-latest'),
    'jev_timeout': int(os.environ.get('ZAI_JEV_TIMEOUT') or 30),
    # TypeSafe rejects any side under 280px; a piece sprite can be 52px wide.
    'jev_min_side': 280,
    'enable_energy_methods': True,
    'result_poll_count': 120,
    # Ground-truth labels: every drag outcome is appended to JSONL so methods can
    # later be scored against what actually passed. Diagnostic only.
    'captcha_labels': True,
    'captcha_labels_file': '',        # '' = $ZAI_OUTPUT_DIR/captcha_labels.jsonl
    'max_drag_corrections': 5,
    'drag_multiplier': 1.0,
    'drag_dead_zone': 60.0,
    'drag_ratio': 1.0,
    'mail_domains': [],            # extra personal domains; ZAI_MAIL_DOMAIN picks one per signup
    'mail_domain': '',             # REQUIRED: user's own catch-all domain (dashboard/env sets it). No bundled default — signing up on a stranger's domain burns accounts.
    'manual_captcha': False,       # True (or env ZAI_MANUAL=1): you solve the slider by hand
    # Captcha strategy when not manual:
    #   'auto'    — CV ensemble + gateway-AI judge fused by the weighted vote
    #   'ai'      — ONLY the gateway-AI judge (one judge, one answer)
    #   'classic' — ONLY the pre-AI CV ensemble (ddddocr/cv2/variance/energy)
    # ZAI_CAPTCHA_STRATEGY overrides per run; the gateway sets it per worker.
    'captcha_strategy': os.environ.get('ZAI_CAPTCHA_STRATEGY', 'auto'),
    'proxy': None,                 # single proxy URL, or use env ZAI_PROXY
    'proxy_retries': 5,            # auto-rotate to a fresh proxy on failure (proxy mode only)
    'invite_code': 'MT9GNDQ8',     # referral Global Build claim; '' disables, ZAI_INVITE_CODE overrides
    'mail_inbox_url': None,        # e.g. https://zai-mail.<you>.workers.dev/inbox
    'mail_inbox_secret': None,     # same value as INBOX_SECRET in the worker
    'max_acceptable_spread': 30.0,
    'min_acceptable_confidence': 0.40,
    'drag_easing': 'smoothstep',
    'drag_wobble': 0.5,
    'drag_wobble_freq': 2.5,
    'micro_jitter': 0.2,
    'hover_before_drag': True,
    'hover_count': (3, 6),
    'log_level': 'INFO',
    'log_to_file': True,
    'log_to_console': True,
    'log_file': os.path.join(_out, 'output.txt'),
    'save_screenshots': True,
    'save_captcha_images': True,
    'track_timing': True,
    'log_dir': _out,
    'screenshot_dir': _out,
    'data_dir': _out,
    'output_dir': _out,
    'debug_dir': _out,
    # gateway-AI captcha method: the local ZcodeGateway's GLM vision model
    # as a fallback distance estimator when the CV methods all fail.
    # ZAI_GATEWAY_URL / ZAI_GATEWAY_KEY are set by the gateway when it
    # spawns workers; standalone runs can export them manually.
    'custom_ai': os.environ.get('ZAI_CUSTOM_AI', '0') == '1',
    'gateway_url': (os.environ.get('ZAI_AI_URL', '') if os.environ.get('ZAI_CUSTOM_AI') == '1'
                    else os.environ.get('ZAI_GATEWAY_URL', 'http://127.0.0.1:8788')),
    'gateway_key': (os.environ.get('ZAI_AI_KEY', '') if os.environ.get('ZAI_CUSTOM_AI') == '1'
                    else os.environ.get('ZAI_GATEWAY_KEY', '')),
    'gateway_ai_model': (os.environ.get('ZAI_AI_MODEL', 'gpt-4o-mini') if os.environ.get('ZAI_CUSTOM_AI') == '1'
                         # the gateway passes GLM-5.3-Flash (zcode_gateway/generator.py); empty = default
                         else os.environ.get('ZAI_GATEWAY_AI_MODEL') or 'GLM-5.3-Flash'),
    'gateway_ai_effort': os.environ.get('ZAI_GATEWAY_AI_EFFORT') or 'low',
    # The judge answers a captcha distance in one shot. 45s was too tight: a
    # GLM-5.3-Flash call measured 56.4s end-to-end on the VPS, so every attempt
    # died at the deadline and the run burned all 15 tries without solving one.
    'gateway_ai_timeout': int(os.environ.get('ZAI_GATEWAY_AI_TIMEOUT') or 90),
    # its own ceiling, NOT a share of the one above: the first answer is what the
    # drag depends on, the refinement is optional. Defaults below the first-call
    # budget so a slow model cannot spend it twice.
    'ai_confirm_timeout': int(os.environ.get('ZAI_AI_CONFIRM_TIMEOUT') or 40),
    # OFF by default: the judge takes a median 69s for its first answer, and the
    # confirm pass timed out on 23/34 drags for zero accepted refinements.
    'ai_confirm_pass': os.environ.get('ZAI_AI_CONFIRM_PASS', '0').strip() in ('1', 'true', 'yes', 'on'),
    # How long to wait for the judge when the CV methods already have a
    # candidate. DEFAULTS TO THE FULL BUDGET: the judge is the best method
    # (6/9 on real solves) and it genuinely needs a median 69s to answer. A
    # 25s cap was tried and cut judge presence from 58% to 21% of drags, taking
    # the solve rate from 10% down to 7% with it. Lower this only with a judge
    # that answers fast enough to afford it.
    'ai_wait_with_cv': int(os.environ.get('ZAI_AI_WAIT_WITH_CV') or 90),
    # Spread above which the AI answer is promoted to rank 1. Ranking matters
    # more than it looks: a failed drag serves a NEW image and resets
    # _rotate, so only rank 1 is ever dragged — a wrong rank 1 wastes the
    # attempt outright. Live data 2026-12-09: gradient/laplacian lock onto the
    # yellow grid lines (peaks at exactly 300/360/420 on a 600px image), so
    # their agreement is a false consensus, and promoting the lone AI answer
    # above every cluster lost ~20 attempts. The one solve of the session had
    # no AI answer and let a 2-method cluster at the true hole lead.
    'ai_first_spread': float(os.environ.get('ZAI_AI_FIRST_SPREAD') or 1000),
    'gateway_ca_file': os.environ.get('ZAI_GATEWAY_CA_FILE', ''),
    'enable_gateway_ai': True,
}
