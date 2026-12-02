import React, { useEffect, useRef, useState } from 'react';
import {
  Animated,
  Easing,
  Pressable,
  StyleSheet,
  Text,
  View,
} from 'react-native';
import Svg, {
  Circle,
  Defs,
  Ellipse,
  G,
  LinearGradient as SvgLinearGradient,
  Path,
  Polygon,
  RadialGradient,
  Rect,
  Stop,
} from 'react-native-svg';
import * as Haptics from 'expo-haptics';
import { AVATAR_SKINS } from '../theme/tokens';
import { AvatarActionMode, AvatarConfig, AvatarSkin } from '../types/api';

interface Props {
  config?: AvatarConfig;
  size?: number;
  mode?: AvatarActionMode;
  interactive?: boolean;
  showActionStage?: boolean;
  onPress?: () => void;
}

const MODE_EYE_ACCENT: Record<AvatarActionMode, string> = {
  idle: '#7DD3FC',
  thinking: '#38BDF8',
  github_push: '#10B981',
  notion_sync: '#F59E0B',
  calendar_sync: '#60A5FA',
  memory_save: '#C084FC',
  celebrate: '#FACC15',
};

export const SapticAvatar3D: React.FC<Props> = ({
  config,
  size = 84,
  mode = 'idle',
  interactive = true,
  showActionStage = false,
  onPress,
}) => {
  const skinKey: AvatarSkin =
    config?.preset_skin && AVATAR_SKINS[config.preset_skin]
      ? config.preset_skin
      : 'saptic_classic';
  const palette = AVATAR_SKINS[skinKey];
  const shellMid = config?.primary_color || palette.coreMid;
  const shellLight = palette.coreLight;
  const shellDeep = palette.coreDeep;
  const rimCol = palette.rim;
  const baseEyeColor = config?.eye_color || palette.eyeGlow;
  const workEyeColor = MODE_EYE_ACCENT[mode] || '#38BDF8';
  const auraCol = mode === 'idle' ? (config?.aura_color || palette.aura) : workEyeColor;

  const eyeStyle = config?.eye_style || 'classic';
  const hat = config?.hat || 'none';
  const costume = config?.costume || 'none';

  const bounceAnim = useRef(new Animated.Value(0)).current;
  const spinAnim = useRef(new Animated.Value(0)).current;
  const ringOrbitAnim = useRef(new Animated.Value(0)).current;
  const ringRockAnim = useRef(new Animated.Value(0)).current;
  const eyePulseAnim = useRef(new Animated.Value(0)).current;
  const tapSpinAnim = useRef(new Animated.Value(0)).current;
  const packet1Anim = useRef(new Animated.Value(0)).current;
  const packet2Anim = useRef(new Animated.Value(0)).current;
  const packet3Anim = useRef(new Animated.Value(0)).current;

  const [isBlinking, setIsBlinking] = useState(false);

  // Natural blinking loop
  useEffect(() => {
    if (eyeStyle === 'visor' || eyeStyle === 'shades') return;
    let alive = true;
    const iv = setInterval(() => {
      if (!alive) return;
      setIsBlinking(true);
      setTimeout(() => alive && setIsBlinking(false), 140);
    }, 3300);
    return () => {
      alive = false;
      clearInterval(iv);
    };
  }, [eyeStyle]);

  // Continuous 3D orb rotation, bounce, Saturn ring spin & dynamic eye color shift
  useEffect(() => {
    bounceAnim.setValue(0);
    spinAnim.setValue(0);
    ringOrbitAnim.setValue(0);
    ringRockAnim.setValue(0);
    eyePulseAnim.setValue(0);

    const bounceDur = mode === 'celebrate' ? 420 : mode === 'thinking' ? 540 : 1400;
    const bounceLoop = Animated.loop(
      Animated.sequence([
        Animated.timing(bounceAnim, {
          toValue: 1,
          duration: bounceDur,
          easing: Easing.inOut(Easing.sin),
          useNativeDriver: true,
        }),
        Animated.timing(bounceAnim, {
          toValue: 0,
          duration: bounceDur,
          easing: Easing.inOut(Easing.sin),
          useNativeDriver: true,
        }),
      ])
    );

    const sphereSpinDur = mode === 'thinking' ? 1400 : mode === 'celebrate' ? 950 : 4400;
    const spinLoop = Animated.loop(
      Animated.timing(spinAnim, {
        toValue: 1,
        duration: sphereSpinDur,
        easing: mode === 'thinking' || mode === 'celebrate' ? Easing.linear : Easing.inOut(Easing.sin),
        useNativeDriver: true,
      })
    );

    const ringDur = mode === 'idle' ? 2800 : 1100;
    const ringLoop = Animated.loop(
      Animated.timing(ringOrbitAnim, {
        toValue: 1,
        duration: ringDur,
        easing: Easing.linear,
        useNativeDriver: true,
      })
    );

    const rockLoop = Animated.loop(
      Animated.sequence([
        Animated.timing(ringRockAnim, {
          toValue: 1,
          duration: mode === 'idle' ? 2200 : 850,
          easing: Easing.inOut(Easing.sin),
          useNativeDriver: true,
        }),
        Animated.timing(ringRockAnim, {
          toValue: 0,
          duration: mode === 'idle' ? 2200 : 850,
          easing: Easing.inOut(Easing.sin),
          useNativeDriver: true,
        }),
      ])
    );

    const eyeDur = mode === 'idle' ? 2100 : 620;
    const eyeLoop = Animated.loop(
      Animated.sequence([
        Animated.timing(eyePulseAnim, {
          toValue: 1,
          duration: eyeDur,
          easing: Easing.inOut(Easing.sin),
          useNativeDriver: true,
        }),
        Animated.timing(eyePulseAnim, {
          toValue: 0,
          duration: eyeDur,
          easing: Easing.inOut(Easing.sin),
          useNativeDriver: true,
        }),
      ])
    );

    bounceLoop.start();
    spinLoop.start();
    ringLoop.start();
    rockLoop.start();
    eyeLoop.start();

    return () => {
      bounceLoop.stop();
      spinLoop.stop();
      ringLoop.stop();
      rockLoop.stop();
      eyeLoop.stop();
    };
  }, [mode, bounceAnim, spinAnim, ringOrbitAnim, ringRockAnim, eyePulseAnim]);

  // Action air-packet loop for GitHub push / Notion sync / Calendar / Memory
  const isPacketMode =
    mode === 'github_push' ||
    mode === 'notion_sync' ||
    mode === 'calendar_sync' ||
    mode === 'memory_save' ||
    mode === 'thinking';

  useEffect(() => {
    if (!isPacketMode) {
      packet1Anim.setValue(0);
      packet2Anim.setValue(0);
      packet3Anim.setValue(0);
      return;
    }
    const makeStream = (val: Animated.Value, delayMs: number) =>
      Animated.loop(
        Animated.sequence([
          Animated.delay(delayMs),
          Animated.timing(val, {
            toValue: 1,
            duration: 1050,
            easing: Easing.out(Easing.cubic),
            useNativeDriver: true,
          }),
          Animated.timing(val, { toValue: 0, duration: 0, useNativeDriver: true }),
        ])
      );
    const s1 = makeStream(packet1Anim, 0);
    const s2 = makeStream(packet2Anim, 350);
    const s3 = makeStream(packet3Anim, 700);
    s1.start();
    s2.start();
    s3.start();
    return () => {
      s1.stop();
      s2.stop();
      s3.stop();
    };
  }, [isPacketMode, packet1Anim, packet2Anim, packet3Anim]);

  const handlePress = () => {
    if (!interactive) return;
    Haptics.impactAsync(Haptics.ImpactFeedbackStyle.Light).catch(() => {});
    tapSpinAnim.setValue(0);
    Animated.timing(tapSpinAnim, {
      toValue: 1,
      duration: 650,
      easing: Easing.out(Easing.back(1.3)),
      useNativeDriver: true,
    }).start();
    onPress?.();
  };

  const amp = mode === 'celebrate' ? size * 0.14 : mode === 'thinking' ? size * 0.095 : size * 0.065;
  const translateY = bounceAnim.interpolate({
    inputRange: [0, 1],
    outputRange: [0, -amp],
  });
  const shadowScale = bounceAnim.interpolate({
    inputRange: [0, 1],
    outputRange: [1, 0.72],
  });
  const shadowOpacity = bounceAnim.interpolate({
    inputRange: [0, 1],
    outputRange: [0.16, 0.06],
  });

  const rotateYLoop =
    mode === 'thinking' || mode === 'celebrate'
      ? spinAnim.interpolate({ inputRange: [0, 1], outputRange: ['0deg', '360deg'] })
      : mode === 'github_push' || mode === 'notion_sync'
      ? spinAnim.interpolate({ inputRange: [0, 0.5, 1], outputRange: ['-16deg', '14deg', '-16deg'] })
      : spinAnim.interpolate({ inputRange: [0, 0.25, 0.5, 0.75, 1], outputRange: ['0deg', '12deg', '0deg', '-12deg', '0deg'] });

  const tapSpinDeg = tapSpinAnim.interpolate({
    inputRange: [0, 1],
    outputRange: ['0deg', '360deg'],
  });

  // Ring rock + 360 orbiting metallic highlight spark
  const ringRockDeg = ringRockAnim.interpolate({
    inputRange: [0, 1],
    outputRange: mode === 'idle' ? ['-20deg', '-12deg'] : ['-28deg', '6deg'],
  });

  const orbBoxSize = size;
  const rOrb = orbBoxSize * 0.5;
  // Front-half orbiting glint bead tracking tilted Saturn ring ellipse
  const glintX = ringOrbitAnim.interpolate({
    inputRange: [0, 0.25, 0.5, 0.75, 1],
    outputRange: [-rOrb * 0.9, 0, rOrb * 0.9, 0, -rOrb * 0.9],
  });
  const glintY = ringOrbitAnim.interpolate({
    inputRange: [0, 0.25, 0.5, 0.75, 1],
    outputRange: [rOrb * 0.22, rOrb * 0.34, -rOrb * 0.22, -rOrb * 0.34, rOrb * 0.22],
  });
  const glintFrontOpacity = ringOrbitAnim.interpolate({
    inputRange: [0, 0.48, 0.52, 0.98, 1],
    outputRange: [1, 1, 0.18, 0.18, 1],
  });

  const eyeAccentOpacity = eyePulseAnim.interpolate({
    inputRange: [0, 1],
    outputRange: mode === 'idle' ? [0.12, 0.55] : [0.35, 0.98],
  });

  const stageWidth = showActionStage ? Math.max(size * 2.55, 220) : size * 1.32;

  const renderPacket = (anim: Animated.Value, symbol: string, yCurve: number, keyIdx: number) => {
    const px = anim.interpolate({
      inputRange: [0, 1],
      outputRange: [size * 0.42, showActionStage ? stageWidth - size * 0.72 : size * 0.95],
    });
    const py = anim.interpolate({
      inputRange: [0, 0.5, 1],
      outputRange: [size * 0.44, size * 0.44 - yCurve, size * 0.42],
    });
    const op = anim.interpolate({
      inputRange: [0, 0.15, 0.85, 1],
      outputRange: [0, 1, 1, 0],
    });
    const sc = anim.interpolate({
      inputRange: [0, 0.5, 1],
      outputRange: [0.6, 1.15, 0.65],
    });
    return (
      <Animated.View
        key={keyIdx}
        pointerEvents="none"
        style={[
          styles.packetPill,
          {
            backgroundColor: auraCol,
            opacity: op,
            transform: [{ translateX: px }, { translateY: py }, { scale: sc }],
          },
        ]}
      >
        <Text style={styles.packetText}>{symbol}</Text>
      </Animated.View>
    );
  };

  const targetBadge =
    mode === 'github_push'
      ? { icon: '</>', label: 'GitHub Push', color: '#0F172A' }
      : mode === 'notion_sync'
      ? { icon: 'N', label: 'Notion Sync', color: '#1E293B' }
      : mode === 'calendar_sync'
      ? { icon: 'G', label: 'Google Sync', color: '#2563EB' }
      : mode === 'memory_save'
      ? { icon: '☁', label: 'Cloudy Vault', color: '#7C3AED' }
      : null;

  const renderFaceplateEyes = (col: string, bloomOpacity: number) => {
    if (isBlinking) {
      return (
        <G>
          <Path d="M 42 54 Q 48 56 54 54" stroke={col} strokeWidth="3.2" fill="none" strokeLinecap="round" />
          <Path d="M 66 54 Q 72 56 78 54" stroke={col} strokeWidth="3.2" fill="none" strokeLinecap="round" />
        </G>
      );
    }
    if (eyeStyle === 'happy') {
      return (
        <G>
          <Path d="M 42 56 Q 48 48 54 56" stroke={col} strokeWidth="3.8" fill="none" strokeLinecap="round" />
          <Path d="M 66 56 Q 72 48 78 56" stroke={col} strokeWidth="3.8" fill="none" strokeLinecap="round" />
        </G>
      );
    }
    if (eyeStyle === 'visor') {
      return (
        <G>
          <Rect x="38" y="48" width="44" height="11" rx="5.5" fill={col} opacity={bloomOpacity * 0.35} />
          <Rect x="41" y="50" width="38" height="7" rx="3.5" fill={col} />
        </G>
      );
    }
    if (eyeStyle === 'shades') {
      return (
        <G>
          <Rect x="39" y="47" width="18" height="12" rx="4" fill="#020617" stroke={col} strokeWidth="1.6" />
          <Rect x="63" y="47" width="18" height="12" rx="4" fill="#020617" stroke={col} strokeWidth="1.6" />
          <Rect x="57" y="51" width="6" height="2.5" fill={col} />
        </G>
      );
    }
    if (eyeStyle === 'wink') {
      return (
        <G>
          <Ellipse cx="47" cy="54" rx="5.8" ry="4.8" fill={col} opacity={bloomOpacity} />
          <Path d="M 66 55 Q 72 49 78 55" stroke={col} strokeWidth="3.4" fill="none" strokeLinecap="round" />
        </G>
      );
    }
    if (eyeStyle === 'sparkle') {
      return (
        <G>
          <Polygon points="47,47 49,52 54,54 49,56 47,61 45,56 40,54 45,52" fill={col} />
          <Polygon points="73,47 75,52 80,54 75,56 73,61 71,56 66,54 71,52" fill={col} />
        </G>
      );
    }
    /* Classic SapticAI luminous curved oval eyes matching photo */
    return (
      <G>
        <Ellipse cx="47" cy="54" rx="8" ry="6.5" fill={col} opacity={bloomOpacity * 0.32} />
        <Ellipse cx="73" cy="54" rx="8" ry="6.5" fill={col} opacity={bloomOpacity * 0.32} />
        <Path d="M 41 55 Q 47 48 53 55 Q 47 59 41 55 Z" fill={col} />
        <Path d="M 67 55 Q 73 48 79 55 Q 73 59 67 55 Z" fill={col} />
      </G>
    );
  };

  return (
    <View style={[styles.container, { width: stageWidth, minHeight: size * 1.12 }]}>
      {showActionStage && targetBadge && (
        <View style={[styles.stageNode, { right: 6, top: size * 0.22 }]}>
          <View style={[styles.targetOrb, { backgroundColor: targetBadge.color, borderColor: auraCol }]}>
            <Text style={styles.targetIcon}>{targetBadge.icon}</Text>
          </View>
          <Text style={styles.targetLabel}>{targetBadge.label}</Text>
        </View>
      )}

      {showActionStage && isPacketMode && targetBadge && (
        <View style={[StyleSheet.absoluteFill, { zIndex: 8 }]} pointerEvents="none">
          {renderPacket(packet1Anim, mode === 'github_push' ? '{}' : '✦', 24, 1)}
          {renderPacket(packet2Anim, mode === 'github_push' ? '10' : '◈', 8, 2)}
          {renderPacket(packet3Anim, mode === 'github_push' ? '↑' : '●', 32, 3)}
        </View>
      )}

      <Pressable
        onPress={handlePress}
        disabled={!interactive}
        style={[
          styles.avatarCenter,
          showActionStage && targetBadge ? { alignSelf: 'flex-start', marginLeft: 4 } : null,
        ]}
      >
        {/* Main Floating + Bouncing Assembly (Sphere + Spinning Saturn Ring) */}
        <Animated.View
          style={{
            width: orbBoxSize * 1.24,
            height: orbBoxSize * 1.06,
            alignItems: 'center',
            justifyContent: 'center',
            transform: [{ translateY }],
          }}
        >
          {/* LAYER A: Back Half of Tilted Saturn Orbital Ring (behind sphere) */}
          <Animated.View
            pointerEvents="none"
            style={[
              StyleSheet.absoluteFill,
              {
                alignItems: 'center',
                justifyContent: 'center',
                transform: [{ rotate: ringRockDeg }],
              },
            ]}
          >
            <Svg width={orbBoxSize * 1.24} height={orbBoxSize * 1.06} viewBox="0 0 148 126">
              <Defs>
                <SvgLinearGradient id="ringBack" x1="0%" y1="0%" x2="100%" y2="0%">
                  <Stop offset="0%" stopColor={shellLight} stopOpacity="0.95" />
                  <Stop offset="50%" stopColor={shellMid} stopOpacity="0.85" />
                  <Stop offset="100%" stopColor={shellDeep} stopOpacity="0.95" />
                </SvgLinearGradient>
              </Defs>
              {/* Top-back half of ellipse */}
              <Path
                d="M 10 63 A 64 21 0 0 1 138 63"
                fill="none"
                stroke="url(#ringBack)"
                strokeWidth="4.2"
                strokeLinecap="round"
              />
            </Svg>
          </Animated.View>

          {/* LAYER B: 3D Metallic Sculpted Sphere + S-Cutout Liquid Glass Face */}
          <Animated.View
            style={{
              transform: [
                { perspective: 750 },
                { rotateY: rotateYLoop },
                { rotateY: tapSpinDeg },
              ],
            }}
          >
            <Svg width={orbBoxSize} height={orbBoxSize} viewBox="0 0 120 120">
              <Defs>
                {/* Brushed 3D Chrome Outer Sphere Gradient */}
                <RadialGradient id="chromeShell" cx="35%" cy="22%" r="74%">
                  <Stop offset="0%" stopColor="#FFFFFF" stopOpacity="1" />
                  <Stop offset="24%" stopColor={shellLight} stopOpacity="1" />
                  <Stop offset="66%" stopColor={shellMid} stopOpacity="1" />
                  <Stop offset="100%" stopColor={shellDeep} stopOpacity="1" />
                </RadialGradient>
                {/* Deep Recessed Liquid Glass Faceplate Dome */}
                <RadialGradient id="glassDome" cx="50%" cy="32%" r="68%">
                  <Stop offset="0%" stopColor="#475569" stopOpacity="0.95" />
                  <Stop offset="45%" stopColor="#1E293B" stopOpacity="0.98" />
                  <Stop offset="100%" stopColor="#050811" stopOpacity="1" />
                </RadialGradient>
                {/* Outer Metallic Rim Edge */}
                <SvgLinearGradient id="rimMetallic" x1="0%" y1="0%" x2="100%" y2="100%">
                  <Stop offset="0%" stopColor="#FFFFFF" stopOpacity="0.9" />
                  <Stop offset="50%" stopColor={rimCol} stopOpacity="0.8" />
                  <Stop offset="100%" stopColor="#1E293B" stopOpacity="0.9" />
                </SvgLinearGradient>
              </Defs>

              {/* Costume behind sphere */}
              {costume === 'cape' && (
                <Path
                  d="M 30 62 Q 10 92 22 109 L 60 100 L 98 109 Q 110 92 90 62 Z"
                  fill="#EF4444"
                  opacity={0.92}
                />
              )}
              {costume === 'jetpack' && (
                <G>
                  <Rect x="15" y="52" width="12" height="32" rx="5" fill="#64748B" />
                  <Rect x="93" y="52" width="12" height="32" rx="5" fill="#64748B" />
                  <Polygon points="18,86 24,86 21,103" fill="#F97316" />
                  <Polygon points="96,86 102,86 99,103" fill="#F97316" />
                </G>
              )}

              {hat === 'halo' && (
                <Ellipse cx="60" cy="14" rx="23" ry="5.5" fill="none" stroke="#FACC15" strokeWidth="4" />
              )}

              {/* Outer Brushed Chrome 3D Sphere */}
              <Circle
                cx="60"
                cy="62"
                r="40"
                fill="url(#chromeShell)"
                stroke="url(#rimMetallic)"
                strokeWidth="2.4"
              />

              {/* Dark Smoked Liquid-Glass Faceplate Recess (Exact Sculpted Saptic Shape) */}
              <Path
                d="M 60 28 C 78 28, 86 41, 86 55 C 86 67, 78 74, 70 77 C 66 78, 66 84, 72 87 C 80 90, 75 97, 60 97 C 46 97, 39 91, 44 84 C 48 79, 53 79, 53 75 C 53 71, 34 69, 34 55 C 34 40, 43 28, 60 28 Z"
                fill="url(#glassDome)"
                stroke="#CBD5E1"
                strokeWidth="1.6"
                opacity={0.97}
              />

              {/* Sculpted Chrome Cheek Contours Framing the Visor */}
              <Path
                d="M 23 56 C 24 72, 34 80, 44 82 C 36 88, 41 96, 52 99"
                fill="none"
                stroke="#FFFFFF"
                strokeWidth="1.6"
                opacity={0.38}
                strokeLinecap="round"
              />

              {/* Top-left Glass Specular Gloss Highlight */}
              <Ellipse
                cx="50"
                cy="39"
                rx="13"
                ry="5.5"
                transform="rotate(-18 50 39)"
                fill="#FFFFFF"
                opacity={0.42}
              />
              <Circle cx="39" cy="46" r="2.6" fill="#FFFFFF" opacity={0.45} />

              {/* Costume Hoodie */}
              {costume === 'hoodie' && (
                <Path
                  d="M 24 78 Q 60 99 96 78 Q 86 104 60 105 Q 34 104 24 78 Z"
                  fill="#1E293B"
                  opacity={0.92}
                />
              )}

              {/* Base Luminous Eyes & Smile */}
              {renderFaceplateEyes(baseEyeColor, 1)}
              <Path
                d="M 52 67 Q 60 73 68 67"
                stroke={baseEyeColor}
                strokeWidth="2.8"
                fill="none"
                strokeLinecap="round"
              />

              {/* Hats */}
              {hat === 'crown' && (
                <Polygon
                  points="39,26 44,10 52,19 60,7 68,19 76,10 81,26"
                  fill="#FBBF24"
                  stroke="#B45309"
                  strokeWidth="1.8"
                />
              )}
              {hat === 'cap' && (
                <G>
                  <Path d="M 31 31 Q 60 9 89 31 Z" fill="#EF4444" />
                  <Rect x="54" y="26" width="42" height="6.5" rx="3" fill="#B91C1C" />
                </G>
              )}
              {hat === 'wizard' && (
                <G>
                  <Ellipse cx="60" cy="28" rx="33" ry="6.5" fill="#4C1D95" />
                  <Polygon points="38,27 60,2 82,27" fill="#6D28D9" />
                  <Polygon points="59,10 61,14 65,14 62,17 63,21 59,18 55,21 56,17 53,14 57,14" fill="#FDE047" />
                </G>
              )}
              {hat === 'headset' && (
                <G>
                  <Path d="M 19 62 C 18 20, 102 20, 101 62" fill="none" stroke="#1E293B" strokeWidth="5.5" />
                  <Rect x="13" y="50" width="11" height="22" rx="5" fill="#3B82F6" />
                  <Rect x="96" y="50" width="11" height="22" rx="5" fill="#3B82F6" />
                </G>
              )}
              {hat === 'astronaut' && (
                <Circle cx="60" cy="61" r="46" fill="none" stroke="#E2E8F0" strokeWidth="3.5" opacity={0.85} />
              )}

              {/* Foreground Costume Props */}
              {costume === 'coffee' && (
                <G>
                  <Rect x="80" y="76" width="18" height="20" rx="4" fill="#FFFFFF" stroke="#94A3B8" strokeWidth="1.5" />
                  <Path d="M 98 80 Q 106 84 98 90" fill="none" stroke="#94A3B8" strokeWidth="2.5" />
                  <Rect x="82" y="79" width="14" height="4" rx="2" fill="#78350F" />
                </G>
              )}
              {costume === 'laptop' && (
                <G>
                  <Rect x="36" y="83" width="48" height="22" rx="4" fill="#334155" stroke="#94A3B8" strokeWidth="1.5" />
                  <Circle cx="60" cy="94" r="3" fill={auraCol} />
                </G>
              )}
            </Svg>

            {/* Dynamic Work-Reactive Eye Color Pulse Overlay (60fps native opacity modulation) */}
            <Animated.View
              pointerEvents="none"
              style={[StyleSheet.absoluteFill, { opacity: eyeAccentOpacity }]}
            >
              <Svg width={orbBoxSize} height={orbBoxSize} viewBox="0 0 120 120">
                {renderFaceplateEyes(workEyeColor, 1)}
                <Path
                  d="M 52 67 Q 60 73 68 67"
                  stroke={workEyeColor}
                  strokeWidth="2.8"
                  fill="none"
                  strokeLinecap="round"
                />
              </Svg>
            </Animated.View>
          </Animated.View>

          {/* LAYER C: Front Half of Tilted Saturn Orbital Ring + Moving Specular Spark (in front of sphere) */}
          <Animated.View
            pointerEvents="none"
            style={[
              StyleSheet.absoluteFill,
              {
                alignItems: 'center',
                justifyContent: 'center',
                transform: [{ rotate: ringRockDeg }],
              },
            ]}
          >
            <Svg width={orbBoxSize * 1.24} height={orbBoxSize * 1.06} viewBox="0 0 148 126">
              <Defs>
                <SvgLinearGradient id="ringFront" x1="0%" y1="0%" x2="100%" y2="0%">
                  <Stop offset="0%" stopColor="#94A3B8" stopOpacity="0.95" />
                  <Stop offset="45%" stopColor="#FFFFFF" stopOpacity="1" />
                  <Stop offset="100%" stopColor={rimCol} stopOpacity="0.95" />
                </SvgLinearGradient>
              </Defs>
              {/* Bottom-front half of ellipse crossing in front of sphere */}
              <Path
                d="M 10 63 A 64 21 0 0 0 138 63"
                fill="none"
                stroke="url(#ringFront)"
                strokeWidth="4.8"
                strokeLinecap="round"
              />
            </Svg>

            {/* Orbiting glowing satellite glint circling the ring */}
            <Animated.View
              style={[
                styles.ringSpark,
                {
                  backgroundColor: mode === 'idle' ? '#FFFFFF' : workEyeColor,
                  shadowColor: workEyeColor,
                  opacity: glintFrontOpacity,
                  transform: [{ translateX: glintX }, { translateY: glintY }],
                },
              ]}
            />
          </Animated.View>
        </Animated.View>

        {/* Subtle Ground Shadow */}
        <Animated.View
          pointerEvents="none"
          style={[
            styles.floorShadow,
            {
              width: orbBoxSize * 0.46,
              height: Math.max(4, orbBoxSize * 0.065),
              backgroundColor: shellDeep,
              opacity: shadowOpacity,
              transform: [{ scaleX: shadowScale }],
            },
          ]}
        />
      </Pressable>
    </View>
  );
};

export const SapticAvatarLoader: React.FC<{
  config?: AvatarConfig;
  size?: number;
  label?: string;
  textColor?: string;
  mode?: AvatarActionMode;
}> = ({ config, size = 34, label, textColor = '#2B6CE6', mode = 'thinking' }) => {
  return (
    <View style={styles.loaderRow}>
      <SapticAvatar3D config={config} size={size} mode={mode} interactive={false} />
      {label ? <Text style={[styles.loaderText, { color: textColor }]}>{label}</Text> : null}
    </View>
  );
};

const styles = StyleSheet.create({
  container: {
    alignItems: 'center',
    justifyContent: 'center',
    position: 'relative',
  },
  avatarCenter: {
    alignItems: 'center',
    justifyContent: 'center',
  },
  ringSpark: {
    position: 'absolute',
    width: 7,
    height: 7,
    borderRadius: 3.5,
    shadowOpacity: 0.9,
    shadowRadius: 6,
    elevation: 4,
  },
  floorShadow: {
    marginTop: 1,
    borderRadius: 99,
  },
  stageNode: {
    position: 'absolute',
    alignItems: 'center',
    zIndex: 6,
  },
  targetOrb: {
    width: 44,
    height: 44,
    borderRadius: 16,
    borderWidth: 2,
    alignItems: 'center',
    justifyContent: 'center',
    shadowColor: '#000',
    shadowOpacity: 0.16,
    shadowRadius: 8,
    elevation: 4,
  },
  targetIcon: {
    color: '#FFFFFF',
    fontWeight: '800',
    fontSize: 14,
  },
  targetLabel: {
    marginTop: 4,
    fontSize: 10,
    fontWeight: '700',
    color: '#475569',
  },
  packetPill: {
    position: 'absolute',
    paddingHorizontal: 6,
    paddingVertical: 2,
    borderRadius: 10,
    shadowColor: '#3B82F6',
    shadowOpacity: 0.45,
    shadowRadius: 6,
  },
  packetText: {
    color: '#FFFFFF',
    fontSize: 10,
    fontWeight: '800',
  },
  loaderRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  loaderText: {
    fontSize: 13,
    fontWeight: '600',
  },
});
