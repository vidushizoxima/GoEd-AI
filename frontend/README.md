# Education Chatbot Widget - Frontend

A lightweight, embeddable chatbot widget built with Vanilla JavaScript.

## 🚀 Quick Start

### For Development
```bash
# No build step needed! Just open in browser
open index.html
```

### For Production (Embedding)
```html
<!-- Add to your website -->
<script src="https://your-cdn.com/chatbot-widget.js"></script>
<script>
  ChatbotWidget.init({
    apiUrl: 'http://localhost:8000',
    primaryColor: '#667eea',
    position: 'bottom-right'
  });
</script>
```

## 📁 File Structure

```
frontend/
├── index.html              # Development test page
├── src/
│   ├── chatbot-widget.js   # Main widget controller
│   ├── session-manager.js  # localStorage session handling
│   ├── api-client.js       # Backend API communication
│   ├── ui-manager.js       # DOM manipulation & rendering
│   └── config.js           # Configuration defaults
├── styles/
│   ├── widget.css          # Main widget styles
│   └── themes.css          # Color themes
└── build/
    └── chatbot-widget.min.js  # Production bundle (created manually)
```

## 🎨 Features

- ✅ Streaming chat responses (NDJSON)
- ✅ Session persistence (localStorage with 7-day expiry)
- ✅ Lead capture (automatic via conversation)
- ✅ Returning user recognition
- ✅ Responsive design
- ✅ Dark mode support
- ✅ Zero dependencies
- ✅ ~10KB total size

## 🔧 Configuration

```javascript
ChatbotWidget.init({
  // Required
  apiUrl: 'http://localhost:8000',
  
  // Optional
  primaryColor: '#667eea',
  position: 'bottom-right',  // or 'bottom-left'
  theme: 'light',            // or 'dark'
  sessionExpiryDays: 7,
  placeholder: 'Type a message...',
  greeting: 'Hi! How can I help you today?'
});
```

## 📚 API Reference

### Widget Methods

```javascript
// Initialize widget
ChatbotWidget.init(config);

// Open/close widget
ChatbotWidget.open();
ChatbotWidget.close();

// Send message programmatically
ChatbotWidget.sendMessage('Hello');

// Clear session
ChatbotWidget.clearSession();
```

## 🧪 Testing

1. **Start your FastAPI backend:**
   ```bash
   cd chatbot
   python main.py  # Runs on http://localhost:8000
   ```

2. **Open test page:**
   ```bash
   cd frontend
   open index.html  # or use Live Server in VS Code
   ```

3. **Test scenarios:**
   - Send 3 messages without providing contact info
   - Provide phone number on 4th message
   - Refresh page (session should persist)
   - Clear cache after 7 days (should ask for info again)

## 📦 Building for Production

Since this is vanilla JS, no build step is strictly needed. However, for optimization:

```bash
# Minify (optional - use online tools or simple script)
# Combine all JS files into one
cat src/config.js src/session-manager.js src/api-client.js src/ui-manager.js src/chatbot-widget.js > build/chatbot-widget.js

# Use online minifier or terser
npx terser build/chatbot-widget.js -o build/chatbot-widget.min.js
```

## 🎯 Browser Support

- Chrome/Edge 90+
- Firefox 88+
- Safari 14+
- Mobile browsers (iOS Safari, Chrome Mobile)

## 📝 License

Private project - All rights reserved
