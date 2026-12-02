import React from 'react';
import { StyleProp, StyleSheet, View, ViewStyle } from 'react-native';
import { BlurView } from 'expo-blur';
import { ThemePalette } from '../theme/tokens';

interface Props {
  theme: ThemePalette;
  children: React.ReactNode;
  style?: StyleProp<ViewStyle>;
  intensity?: number;
  highlight?: boolean;
}

export const LiquidGlassCard: React.FC<Props> = ({
  theme,
  children,
  style,
  intensity = 38,
  highlight = false,
}) => {
  return (
    <View
      style={[
        styles.wrapper,
        {
          borderColor: highlight ? theme.primary + '55' : theme.cardBorder,
          backgroundColor: theme.cardSurface,
          shadowColor: theme.deep,
        },
        style,
      ]}
    >
      <BlurView
        intensity={intensity}
        tint={theme.isDark ? 'dark' : 'light'}
        style={StyleSheet.absoluteFill}
      />
      <View style={styles.inner}>{children}</View>
    </View>
  );
};

const styles = StyleSheet.create({
  wrapper: {
    borderRadius: 24,
    borderWidth: 1,
    overflow: 'hidden',
    shadowOffset: { width: 0, height: 10 },
    shadowOpacity: 0.08,
    shadowRadius: 20,
    elevation: 4,
  },
  inner: {
    padding: 16,
  },
});
