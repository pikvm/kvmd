/*****************************************************************************
#                                                                            #
#    KVMD - The main PiKVM daemon.                                           #
#                                                                            #
#    Copyright (C) 2018-2024  Maxim Devaev <mdevaev@gmail.com>               #
#                                                                            #
#    This program is free software: you can redistribute it and/or modify    #
#    it under the terms of the GNU General Public License as published by    #
#    the Free Software Foundation, either version 3 of the License, or       #
#    (at your option) any later version.                                     #
#                                                                            #
#    This program is distributed in the hope that it will be useful,         #
#    but WITHOUT ANY WARRANTY; without even the implied warranty of          #
#    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the           #
#    GNU General Public License for more details.                            #
#                                                                            #
#    You should have received a copy of the GNU General Public License       #
#    along with this program.  If not, see <https://www.gnu.org/licenses/>.  #
#                                                                            #
*****************************************************************************/


"use strict";


import {tools, $} from "../tools.js";
import {VuMeter} from "./vu.js";
import {wm} from "../wm.js";


var _Janus = null;


export function JanusStreamer(__setActive, __setInactive, __setInfo, __watchHook, __organizeHook) {

	var self = this;

	/************************************************************************/

	var __stop = false;

	var __janus = null;
	var __handle = null;

	var __retry_ensure_timeout = null;
	var __retry_emsg_timeout = null;
	var __info_interval = null;
	var __key_kick_timeout = null;

	var __state = null;
	var __ice = null;

	var __has_audio = false;
	var __use_audio = 0; // Volume
	var __audio_vu = null;

	var __has_mic = false;
	var __mic = {"selected": null, "ready": null};
	var __use_mic_raw = false;
	var __mic_vu = null;

	var __has_camera = false;
	var __camera = {"selected": null, "ready": null};
	var __camera_feat_req = null; // What uStreamer offers in FEATURES
	var __camera_req = null; // What we've requested in WATCH

	var __watching = false; // WATCH was sent for the current session
	var __watch_mic = null;
	var __watch_camera = null;
	var __camera_dirty = false; // Camera state changed while WATCH was held

	var __first_watch = true;
	var __watch_wait_timeout = null;
	var __after_refills = null;

	var __orient = 0;

	var __init__ = function() {
		$("stream-video").muted = true;

		tools.feature.setEnabled($("stream-orient"), true); // Firefox supports this since 157
		tools.feature.setEnabled($("stream-multimedia"), false);
		tools.feature.setEnabled($("stream-audio"), false);
		tools.feature.setEnabled($("stream-mic"), false);
		tools.feature.setEnabled($("stream-mic-raw"), false);
		tools.feature.setEnabled($("stream-camera"), false);

		__audio_vu = new VuMeter($("stream-audio-vu-progress"));
		__mic_vu = new VuMeter($("stream-mic-vu-progress"));
	};

	/************************************************************************/

	self.setOrientation = function(orient) {
		if (__orient !== orient) {
			__orient = orient;
			__destroyJanus();
		}
	};

	var __restartIfWatching = function() {
		// Until WATCH is sent the choice is just remembered: it will be sent
		// with the WATCH itself, so there is nothing to renegotiate yet.
		if (__watching) {
			__destroyJanus();
		}
	};

	self.setAudioVolume = function(volume) {
		let prev = !!__use_audio;
		__use_audio = volume;
		$("stream-video").volume = volume / 100;
		if (__has_audio && (prev !== !!__use_audio)) {
			__restartIfWatching();
		}
	};

	var __setDevice = function(el, input, id) {
		el.value = id;
		tools.storage.set(`stream.${input}.device.id`, id);
		let name = "\u2500 Unknown yet \u2500";
		try {
			name = el.options[el.selectedIndex].innerText;
		} catch {}
		tools.storage.set(`stream.${input}.device.name`, name);
	};

	var __refillDevices = function(input, id, apply_cb) {
		let el = $(`stream-${input}-selector`);
		let turn = (el.__janus_turn || 0) + 1;
		el.__janus_turn = turn;
		if (!id) {
			return; // Invalidate any lookup for the disabled input
		}
		if (id === ".__default__") {
			__setDevice(el, input, id);
			apply_cb(id);
		}
		let av = (input === "mic" ? "audio" : "video");
		_Janus.listDevices(function(devices) {
			if (turn !== el.__janus_turn) {
				return;
			}
			el.options.length = 1;
			let found = false;
			for (let dev of devices) {
				if (dev.kind === av + "input") {
					tools.selector.addOption(el, dev.label, dev.deviceId);
					found ||= (dev.deviceId === id);
				}
			}
			let resolved = (found ? id : ".__default__");
			el.value = resolved;
			if (id !== ".__default__") {
				__setDevice(el, input, resolved);
				apply_cb(resolved);
			}
		}, {[av]: true});
	};

	var __hasPendingInput = function() {
		return (
			(__has_mic && __mic.selected !== __mic.ready)
			|| (__has_camera && __camera.selected !== __camera.ready)
		);
	};

	var __cancelWatchWait = function() {
		clearTimeout(__watch_wait_timeout);
		__watch_wait_timeout = null;
		__after_refills = null;
	};

	var __sendAfterRefills = function() {
		let send = __after_refills;
		__cancelWatchWait();
		send();
	};

	var __setInput = function(input, device, id, reload, is_supported, get_watched) {
		if (device.selected !== id) {
			device.selected = id;
			device.ready = null;
			__refillDevices(input, id, function(resolved) {
				device.selected = resolved;
				device.ready = resolved;
				if (is_supported() && get_watched() !== resolved) {
					__restartIfWatching();
				}
				if (__after_refills && !__hasPendingInput()) {
					__sendAfterRefills();
				}
			});
		}
		if (is_supported() && (reload || (!id && get_watched()))) {
			__restartIfWatching();
		}
		if (__after_refills && !__hasPendingInput()) {
			__sendAfterRefills();
		}
	};

	self.setMicRaw = function(raw) {
		if (__use_mic_raw !== !!raw) {
			__use_mic_raw = !!raw;
			if (__watch_mic) {
				__restartIfWatching(); // The constraints are negotiated with the offer
			}
		}
	};

	self.setMicDevice = function(mic, reload=false) {
		__setInput("mic", __mic, mic || null, reload, () => __has_mic, () => __watch_mic);
	};

	self.setCameraDevice = function(camera, reload=false) {
		__setInput("camera", __camera, camera || null, reload, () => __has_camera, () => __watch_camera);
	};

	self.getName = function() {
		let name = "WebRTC H.264";
		if (__has_audio && !!__use_audio) {
			name += " + Audio";
		}
		if (__watch_mic) {
			name += " + Mic";
		}
		if (__camera_req !== null) {
			let res = __camera_req.resolution;
			name += ` + Cam (${res.width}x${res.height})`;
		}
		return name;
	};
	self.getMode = () => "janus";

	self.getResolution = function() {
		let el = $("stream-video");
		return {
			// Разрешение видео или элемента
			"real_width": (el.videoWidth || el.offsetWidth),
			"real_height": (el.videoHeight || el.offsetHeight),
			"view_width": el.offsetWidth,
			"view_height": el.offsetHeight,
		};
	};

	var __fix_zero_h264_gop = null;
	var __resize_listener_installed = false;

	self.ensureStream = function(state) {
		__state = state;
		__stop = false;
		if (__state && __fix_zero_h264_gop !== __state.h264.gop) {
			// Проблема воспроизводится на фоксе и сафари, и не воспроизводится на хроме.
			// Из параноидельных соображений фикс включен для всех браузеров.
			//
			// В общем, uStreamer делает RTP playout-delay=0,0 при gop=0, и 0,10s для gop>0
			// При смене playout-delay с 0,>0 на 0,0 у браузера сносит крышу и поток фризится.
			// Перезапускаем стрим для этого случая.
			// Потенциально тут может быть гонка между тем, что RTP-пакеты с 0,0
			// еще не дошли, а стрим уже перезапустился, но ничего не поделаешь.
			// Альтернативно можно детектить состояние, когда трафик потребляется,
			// но при этом отображается 0fps (собственно, так и выглядит фриз).
			if (__fix_zero_h264_gop !== null && __state.h264.gop === 0) {
				self.stopStream();
			}
			__fix_zero_h264_gop = __state.h264.gop;
		}
		__ensureJanus(false);
		if (!__resize_listener_installed) {
			$("stream-video").addEventListener("resize", __videoResizeHandler);
			__resize_listener_installed = true;
		}
	};

	self.stopStream = function() {
		__fix_zero_h264_gop = null;
		__stop = true;
		__destroyJanus();
		if (__resize_listener_installed) {
			$("stream-video").removeEventListener("resize", __videoResizeHandler);
			__resize_listener_installed = false;
		}
	};

	var __res = {"width": -1, "height": -1};

	var __videoResizeHandler = function(ev) {
		let el = ev.target;
		if (__res.width !== el.videoWidth || __res.height !== el.videoHeight) {
			__res.width = el.videoWidth;
			__res.height = el.videoHeight;
			__organizeHook();
		}
	};

	var __ensuring = false;

	var __ensureJanus = function(internal) {
		if (__janus === null && !__stop && (!__ensuring || internal)) {
			__ensuring = true;
			__setInactive();
			__setInfo(false, false, "");
			__logInfo("Starting Janus ...");
			__janus = new _Janus({
				"server": tools.makeWsUrl("janus/ws"),
				"ipv6": true,
				"destroyOnUnload": false,
				"iceServers": function() {
					if (__ice !== null && __ice.url) {
						__logInfo("Using the custom ICE Server got from uStreamer:", __ice);
						return [{"urls": __ice.url}];
					} else {
						return [];
					}
				},
				"success": __attachJanus,
				"error": function(error) {
					__logError(error);
					__setInfo(false, false, error);
					__finishJanus();
				},
			});
		}
	};

	var __finishJanus = function() {
		if (__stop) {
			if (__retry_ensure_timeout !== null) {
				clearTimeout(__retry_ensure_timeout);
				__retry_ensure_timeout = null;
			}
			__ensuring = false;
		} else {
			if (__retry_ensure_timeout === null) {
				__retry_ensure_timeout = setTimeout(function() {
					__retry_ensure_timeout = null;
					__ensureJanus(true);
				}, 1000);
			}
		}
		__stopRetryEmsgInterval();
		__stopInfoInterval();
		__stopKeyKick();
		__watching = false;
		__watch_mic = null;
		__watch_camera = null;
		__camera_req = null;
		__cancelWatchWait();
		__camera_dirty = false;
		if (__handle) {
			__logInfo("uStreamer detaching ...:", __handle.getPlugin(), __handle.getId());
			__handle.detach();
			__handle = null;
		}
		__janus = null;
		__setInactive();
		if (__stop) {
			__setInfo(false, false, "");
		}
	};

	var __destroyJanus = function() {
		__audio_vu.detach();
		__mic_vu.detach();
		if (__janus !== null) {
			__janus.destroy();
		}
		__finishJanus();
		let stream = $("stream-video").srcObject;
		if (stream) {
			for (let track of stream.getTracks()) {
				__removeTrack(track);
			}
		}
	};

	var __addTrack = function(track) {
		let el = $("stream-video");
		if (el.srcObject) {
			for (let tr of el.srcObject.getTracks()) {
				if (tr.kind === track.kind && tr.id !== track.id) {
					__removeTrack(tr);
				}
			}
		}
		if (!el.srcObject) {
			el.srcObject = new MediaStream();
		}
		el.srcObject.addTrack(track);
	};

	var __removeTrack = function(track) {
		let el = $("stream-video");
		if (!el.srcObject) {
			return;
		}
		track.stop();
		el.srcObject.removeTrack(track);
		if (el.srcObject.getTracks().length === 0) {
			// MediaStream should be destroyed to prevent old picture freezing
			// on Janus reconnecting.
			el.srcObject = null;
		}
	};

	var __attachJanus = function() {
		if (__janus === null) {
			return;
		}
		__janus.attach({
			"plugin": "janus.plugin.ustreamer",
			"opaqueId": "oid-" + _Janus.randomString(12),

			"success": function(handle) {
				__handle = handle;
				__logInfo("uStreamer attached:", handle.getPlugin(), handle.getId());
				__logInfo("Sending FEATURES ...");
				__handle.send({"message": {"request": "features"}});
			},

			"error": function(error) {
				__logError("Can't attach uStreamer: ", error);
				__setInfo(false, false, error);
				__destroyJanus();
			},

			"connectionState": function(state) {
				__logInfo("Peer connection state changed to", state);
				if (state === "failed") {
					__destroyJanus();
				}
			},

			"iceState": function(state) {
				__logInfo("ICE state changed to", state);
			},

			"webrtcState": function(up) {
				__logInfo("Janus says our WebRTC PeerConnection is", (up ? "up" : "down"), "now");
				if (up) {
					// The PeerConnection is up only now, so any keyframe the encoder
					// produced during negotiation was not delivered to us. Without
					// a fresh one the video stays black (gop=0 means no periodic IDR).
					__startKeyKick();
				} else {
					__stopKeyKick();
				}
			},

			"onmessage": function(msg, jsep) {
				__stopRetryEmsgInterval();

				if (msg.result) {
					__logInfo("Got uStreamer result message:", msg.result); // starting, started, stopped
					if (msg.result.status === "started") {
						__setActive();
						__setInfo(false, false, "");
					} else if (msg.result.status === "stopped") {
						__setInactive();
						__setInfo(false, false, "");
					} else if (msg.result.status === "features") {
						let f = msg.result.features;
						tools.feature.setEnabled($("stream-audio"), (__has_audio = f.audio));
						tools.feature.setEnabled($("stream-mic"), (__has_mic = f.mic));
						tools.feature.setEnabled($("stream-mic-raw"), (__has_mic && !tools.browser.is_safari));
						tools.feature.setEnabled($("stream-camera"), (__has_camera = (f.camera && f.camera.enabled)));
						tools.feature.setEnabled($("stream-multimedia"), (__has_audio || __has_mic || __has_camera));
						__ice = f.ice;
						__camera_feat_req = ((__has_camera && f.camera.request) ? f.camera.request : null);
						__camera_dirty = false; // This is the fresh state
						__sendWatch();
					} else if (msg.result.status === "camera") {
						if (!__watching) {
							__camera_dirty = __has_camera; // FEATURES camera.request is stale now
						} else if (__has_camera && __camera.ready) {
							let action = msg.result.camera.action;
							if (action === "online" && __camera_req === null) {
								__destroyJanus();
							} else if (action == "offline" && __camera_req !== null) {
								__destroyJanus();
							} else if (action === "lost") {
								__destroyJanus();
							}
						}
					}
				} else if (msg.error_code || msg.error) {
					__logError("Got uStreamer error message:", msg.error_code, "-", msg.error);
					__setInfo(false, false, msg.error);
					if (__retry_emsg_timeout === null) {
						__retry_emsg_timeout = setTimeout(function() {
							if (!__stop) {
								__sendStop();
								__sendWatch();
							}
							__retry_emsg_timeout = null;
						}, 2000);
					}
					return;
				} else {
					__logInfo("Got uStreamer other message:", msg);
				}

				if (jsep) {
					__logInfo("Handling SDP:", jsep);

					let audio = (__has_audio && !!__use_audio);

					let mic = null;
					if (__watch_mic) {
						mic = {};
						if (__watch_mic !== ".__default__") {
							mic["deviceId"] = {"exact": __watch_mic};
						}
						if (tools.browser.is_safari && __use_mic_raw) {
							mic["noiseSuppression"] = false;
							mic["autoGainControl"] = false;
						}
					}

					let camera = null;
					if (__camera_req !== null) {
						// Min не помогает от перебора фоксом разрешений, но пусть будет.
						// Помогают пляски в onlocaltrack.
						let w = __camera_req.resolution.width;
						let h = __camera_req.resolution.height;
						camera = {
							"width": {"min": w, "ideal": w, "max": w},
							"height": {"min": h, "ideal": h, "max": h},
							"frameRate": {"ideal": __camera_req.fps, "max": 30},
						};
						if (__watch_camera !== ".__default__") {
							camera["deviceId"] = {"exact": __watch_camera};
						}
					}

					let tracks = [{"type": "video", "capture": camera, "recv": true, "add": true}];
					if (audio || mic) {
						tracks.push({"type": "audio", "capture": mic, "recv": audio, "add": true});
					}
					$("stream-video").muted = !audio;

					__handle.createAnswer({
						"jsep": jsep,

						"tracks": tracks,

						// Chrome is playing OPUS as mono without this hack
						//   - https://issues.webrtc.org/issues/41481053 - IT'S NOT FIXED!
						//   - https://github.com/ossrs/srs/pull/2683/files
						"customizeSdp": function(jsep) {
							jsep.sdp = jsep.sdp.replace("useinbandfec=1", "useinbandfec=1;stereo=1");
						},

						"success": function(jsep) {
							__logInfo("Got SDP:", jsep);
							__sendStart(jsep);
						},

						"error": function(error) {
							let restart = function() {
								try {
									if (error?.name === "OverconstrainedError") {
										// A setter may restart Janus and clear both WATCH selections.
										let reset_mic = (__watch_mic && __mic.selected === __watch_mic);
										let reset_camera = (__watch_camera && __camera.selected === __watch_camera);
										if (reset_mic) {
											self.setMicDevice(".__default__", true);
										}
										if (reset_camera) {
											self.setCameraDevice(".__default__", true);
										}
									}
								} finally {
									__destroyJanus();
								}
							};
							__logInfo("Error on SDP handling:", error);
							__setInfo(false, false, error);
							if (["NotAllowedError", "SecurityError"].includes(error?.name)) {
								let html = "Can't connect with WebRTC (error on SDP handling).<br>";
								if (mic || !!__camera_req) {
									let what = [];
									if (mic) {
										what.push("microphone");
									}
									if (!!__camera_req) {
										what.push("webcam");
									}
									html += `<br>Most likely, your browser blocked <b>a ${what.join(" or ")}</b> usage.`;
									html += " Please unlock it (check the top left corner in the address bar)";
									html += " and press <b>OK</b> to try again.";
								}
								wm.error(html, error).then(restart);
							} else {
								restart();
							}
						},
					});
				}
			},

			"onlocaltrack": async function(track, added) {
				if (added && track.kind === "video") {
					track.contentHint = "detail"; // Webkit
					if (__handle?.webrtcStuff?.pc) {
						for (let sender of __handle.webrtcStuff.pc.getSenders()) {
							if (sender.track === track) {
								if (tools.browser.is_mobile) {
									try {
										__logInfo("Patching camera track for auto-rotate ...");
										let s_track = _makeSmartCameraTrack(track, __camera_req.resolution);
										s_track.contentHint = "detail";
										sender.replaceTrack(s_track);
									} catch (ex) {
										__logError("Can't patch camera track:", ex);
									}
								}

								// Firefox doesn't support contentHint but there is another hack
								//   - https://bugzilla.mozilla.org/show_bug.cgi?id=1831521
								let params = sender.getParameters();
								params.degradationPreference = "maintain-resolution";
								sender.setParameters(params);
								break;
							}
						}
					}
				}
				if (track.kind === "audio") {
					if (added) {
						__mic_vu.attach(track);
					} else {
						__mic_vu.detach();
					}
				}
			},

			"onremotetrack": function(track, id, added, meta) {
				// Chrome sends `muted` notifiation for tracks in `disconnected` ICE state
				// and Janus.js just removes muted track from list of available tracks.
				// But track still exists actually so it's safe to just ignore
				// reason === "mute" and "unmute".
				let reason = (meta || {}).reason;
				__logInfo("Got onremotetrack:", id, added, reason, track, meta);
				if (added && reason === "created") {
					__addTrack(track);
					if (track.kind === "video") {
						//__sendKeyRequired();
						__startInfoInterval();
					}
				} else if (!added && reason === "ended") {
					__removeTrack(track);
				}
				if (reason === "created" && track.kind === "audio") {
					if (added) {
						__audio_vu.attach(track);
					} else {
						__audio_vu.detach();
					}
				}
			},

			"oncleanup": function() {
				__logInfo("Got a cleanup notification");
				__stopInfoInterval();
				__stopKeyKick();
			},
		});
	};

	var __startInfoInterval = function() {
		__stopInfoInterval();
		__setActive();
		__updateInfo();
		__info_interval = setInterval(__updateInfo, 1000);
	};

	var __stopInfoInterval = function() {
		if (__info_interval !== null) {
			clearInterval(__info_interval);
		}
		__info_interval = null;
	};

	var __getDecodedFrames = function() {
		// https://wiki.whatwg.org/wiki/Video_Metrics
		let el = $("stream-video");
		if (el.webkitDecodedFrameCount !== undefined) {
			return el.webkitDecodedFrameCount;
		} else if (el.mozPaintedFrames !== undefined) {
			return el.mozPaintedFrames;
		} else if (el.getVideoPlaybackQuality) {
			return el.getVideoPlaybackQuality().totalVideoFrames;
		}
		return null;
	};

	var __startKeyKick = function() {
		// Fast, bounded keyframe requests until the first frame is decoded.
		// Don't rely on browser PLI (broken in Chromium 147, pikvm/pikvm#1656)
		// or on the 1s bitrate-based fallback in __updateInfo() which needs
		// a couple of seconds of stats before it kicks in.
		__stopKeyKick();
		const delays = [250, 250, 500, 500, 1000]; // Then give up, __updateInfo() takes over
		let base = __getDecodedFrames();
		let attempt = 0;
		let isShown = function() {
			let frames = __getDecodedFrames();
			if (frames !== null && base !== null && frames < base) {
				base = frames; // The element was reset (new srcObject)
			}
			return (
				(frames !== null && base !== null && frames > base)
				|| $("stream-video").readyState >= 2 // HAVE_CURRENT_DATA
			);
		};
		let kick = function() {
			__key_kick_timeout = null;
			if (__handle === null || isShown()) {
				__logInfo("Keyframe kick finished after", attempt, "request(s)");
				return;
			}
			if (attempt === 0) {
				__logInfo("Requesting keyframe until the first video frame ...");
			}
			__handle.send({"message": {"request": "key_required"}});
			if (attempt < delays.length) {
				__key_kick_timeout = setTimeout(kick, delays[attempt]);
			}
			++attempt;
		};
		kick();
	};

	var __stopKeyKick = function() {
		if (__key_kick_timeout !== null) {
			clearTimeout(__key_kick_timeout);
		}
		__key_kick_timeout = null;
	};

	var __stopRetryEmsgInterval = function() {
		if (__retry_emsg_timeout !== null) {
			clearTimeout(__retry_emsg_timeout);
			__retry_emsg_timeout = null;
		}
	};

	const __show_latency = tools.getUrlParam("show_webrtc_latency");
	var __frames = 0;
	var __key_retries = 0;

	var __updateInfo = function() {
		if (__handle !== null) {
			let info = "";
			if (__handle !== null) {
				let kbps = `${__handle.getBitrate()}`.replace("kbits/sec", "kbps");
				info = kbps;

				if (__show_latency) {
					// Firefox: https://bugzilla.mozilla.org/show_bug.cgi?id=1733653

					const receiver = __handle.webrtcStuff.pc.getReceivers()[0];
					const contributing_src = receiver.getSynchronizationSources()[0];
					const capture_ts = contributing_src?.captureTimestamp;
					const offset = (contributing_src?.senderCaptureTimeOffset || 0);

					if (contributing_src && capture_ts) {
						const latency = contributing_src.timestamp - (capture_ts + offset - 2208988800000);
						info += ` / ${latency} ms`;
					}
				}

				let frames = __getDecodedFrames();
				if (frames !== null) {
					let fps = Math.max(0, frames - __frames);
					info += ` / ${fps} dyn.fps`;
					__frames = frames;

					// В Chromium 147 сломались PLI при включенном микрофоне, особенно с gop=0.
					// Запрашиваем кейфреймы руками.
					//   * https://github.com/pikvm/pikvm/issues/1656:
					try {
						let kbps_int = parseInt(kbps.replace("kbps", "").trim());
						if (kbps_int > 0 && fps === 0) {
							if (__key_retries < 3) {
								// Первые три секунды пробуем каждый раз
								__sendKeyRequired();
							} else if (__key_retries % 5 === 0) {
								// Возможно, слишком флудим на плохом канале, пробуем пореже:
								//   - https://github.com/pikvm/pikvm/issues/1717
								__sendKeyRequired();
							}
							__key_retries += 1;
						} else {
							__key_retries = 0;
						}
					} catch (ex) {
						tools.error("Stream [Janus]: Can't verify kbps for PLI:", ex);
					}
				}
			}
			__setInfo(true, __isOnline(), info);
		}
	};

	var __isOnline = function() {
		return !!(__state && __state.source.online);
	};

	var __sendWatch = function() {
		if (__handle) {
			let handle = __handle;
			// The hook may hold the first WATCH until the UI knows the final multimedia
			// choice (the "continue with multimedia?" confirmation). The params are read
			// only then, so the stream is negotiated once with the right tracks.
			let do_send = function() {
				if (__handle !== handle) {
					return; // The session was replaced while waiting
				}
				if (__camera_dirty) {
					// Refresh camera.request; FEATURES will call __sendWatch() again
					__camera_dirty = false;
					__logInfo("Camera changed while waiting, sending FEATURES again ...");
					__handle.send({"message": {"request": "features"}});
					return;
				}
				let audio = (__has_audio && !!__use_audio);
				__watch_mic = (__has_mic ? __mic.ready : null);
				__camera_req = ((__has_camera && __camera.ready) ? __camera_feat_req : null);
				__watch_camera = (__camera_req ? __camera.ready : null);
				__logInfo(`Sending WATCH(orient=${__orient}, audio=${audio}, mic=${__watch_mic}, camera=${__camera_req}) ...`);
				__first_watch = false;
				__watching = true;
				handle.send({"message": {"request": "watch", "params": {
					"orientation": __orient,
					"audio": audio,
					"mic": !!__watch_mic,
					"camera": !!__watch_camera,
				}}});
			};
			let send = function() {
				if (__handle !== handle || __after_refills) {
					return;
				}
				if (__first_watch && __hasPendingInput()) {
					// An unanswered permission prompt can stall listDevices(). At the
					// deadline, WATCH and SDP must both omit unresolved inputs.
					__after_refills = do_send;
					__watch_wait_timeout = setTimeout(__sendAfterRefills, 3000);
				} else {
					do_send();
				}
			};
			let has_mm = (__has_audio || __has_mic || __has_camera);
			if (!__watchHook(send, has_mm)) {
				send(); // A stale stream.js from the browser cache
			}
		}
	};

	var __sendStart = function(jsep) {
		if (__handle) {
			__logInfo("Sending START ...");
			__handle.send({"message": {"request": "start"}, "jsep": jsep});
		}
	};

	var __sendKeyRequired = function() {
		if (__handle) {
			__logInfo("Sending KEY_REQUIRED ...");
			__handle.send({"message": {"request": "key_required"}});
		}
	};

	var __sendStop = function() {
		__stopInfoInterval();
		__stopKeyKick();
		if (__handle) {
			__logInfo("Sending STOP ...");
			__handle.send({"message": {"request": "stop"}});
			__handle.hangup();
		}
	};

	var __logInfo = (...args) => tools.info("Stream [Janus]:", ...args);
	var __logError = (...args) => tools.error("Stream [Janus]:", ...args);

	__init__();
}

JanusStreamer.ensure_janus = function(cb) {
	if (_Janus === null) {
		import("./janus.js").then((module) => {
			module.Janus.init({
				"debug": "all",
				"callback": function() {
					_Janus = module.Janus;
					cb(true);
				},
			});
		}).catch((ex) => {
			tools.error("Stream: Can't import Janus module:", ex);
			cb(false);
		});
	} else {
		cb(true);
	}
};

JanusStreamer.is_webrtc_available = function() {
	return !!window.RTCPeerConnection;
};

function _makeSmartCameraTrack(track, res) {
	const canvas = document.createElement("canvas");
	canvas.width = res.width;
	canvas.height = res.height;

	const readable = new ReadableStream({
		async start(controller) {
			this.__ctx = canvas.getContext("2d", {"desynchronized": true});
			track.addEventListener("ended", () => controller.close(), {"once": true});
			this.__el_video = document.createElement("video");
			this.__el_video.srcObject = new MediaStream([track]);
			await Promise.all([this.__el_video.play(), new Promise(r => this.__el_video.onloadedmetadata = r)]);
			this.__ts = performance.now();
		},
		async pull(controller) {
			if (track.readyState == "ended") {
				return controller.close();
			}
			const fps = (track.getSettings().frameRate || 30);
			while (performance.now() - this.__ts < (1000 / fps)) {
				await new Promise(r => requestAnimationFrame(r));
				if (track.readyState == "ended") {
					return controller.close();
				}
			}
			this.__ts = performance.now();
			if (this.__el_video.videoWidth == res.width) {
				this.__ctx.drawImage(this.__el_video, 0, 0);
			} else if (this.__el_video.videoWidth == res.height) {
				const sw = this.__el_video.videoWidth; // Source
				const sh = this.__el_video.videoHeight;
				const dw = res.width; // Dest
				const dh = res.height;

				const th = sw * (dh / dw); // Cropped height
				const ph = (sh - th) / 2; // Y padding

				this.__ctx.drawImage(
					this.__el_video,
					0, ph, // Source (x,y)
					sw, th, // Source size
					0, 0, // Dest (x,y)
					dw, dh); // Dest size
			}
			controller.enqueue(new VideoFrame(canvas, {"timestamp": this.__ts}));
		},
	});

	const writable = new WritableStream({
		write(frame) { frame.close(); },
	});

	readable.pipeTo(writable);

	return canvas.captureStream().getVideoTracks()[0];
};
